import ctypes as c, json, logging, pathlib, re, subprocess, threading, time

usb = c.CDLL('libusb-1.0.so.0')
ptr = c.c_void_p
usb.libusb_init.argtypes = [c.POINTER(ptr)]
usb.libusb_get_device_list.argtypes = [ptr, c.POINTER(c.POINTER(ptr))]
usb.libusb_get_device_list.restype = c.c_ssize_t
usb.libusb_get_bus_number.argtypes = [ptr]; usb.libusb_get_bus_number.restype = c.c_uint8
usb.libusb_get_device_address.argtypes = [ptr]; usb.libusb_get_device_address.restype = c.c_uint8
usb.libusb_open.argtypes = [ptr,c.POINTER(ptr)]
usb.libusb_free_device_list.argtypes = [c.POINTER(ptr),c.c_int]
usb.libusb_claim_interface.argtypes = [ptr,c.c_int]
usb.libusb_release_interface.argtypes = [ptr,c.c_int]
usb.libusb_close.argtypes = [ptr]; usb.libusb_exit.argtypes = [ptr]
usb.libusb_bulk_transfer.argtypes = [ptr,c.c_ubyte,ptr,c.c_int,c.POINTER(c.c_int),c.c_uint]

AT_END = re.compile(rb'(?:^|\r?\n)(?:OK|ERROR|\+(?:CME|CMS) ERROR(?::[^\r\n]*)?)\r?\n')
AT_ERROR = re.compile(rb'(?:^|\r?\n)(?:ERROR|\+(?:CME|CMS) ERROR(?::[^\r\n]*)?)\r?\n')

class ATCommandError(RuntimeError):
    """The modem explicitly rejected an AT command."""


class USBAT:
    def __init__(self, device):
        self.path=pathlib.Path('/sys/bus/usb/devices')/device; self.ctx=ptr(); self.handle=ptr(); self.channel=0; self.lock=threading.Lock(); self.port=3 if (self.path/'idProduct').read_text().strip() == '0536' else 4
        self.atr=None; self.lines=b''; self.awaiting_terminal=False; self.atr_mode=None; self.atr_supported=True; self.monitor_stop=threading.Event(); self.monitor=None; self.monitor_error=None; self.stk_event=None; self.sms_event=None; self.sms_pending=False; self.ussd_event=None
    def __enter__(self):
        if usb.libusb_init(c.byref(self.ctx)) != 0: raise RuntimeError('无法初始化 USB')
        bus=int((self.path/'busnum').read_text()); address=int((self.path/'devnum').read_text())
        devices=c.POINTER(ptr)(); count=usb.libusb_get_device_list(self.ctx,c.byref(devices))
        for i in range(count):
            if usb.libusb_get_bus_number(devices[i])==bus and usb.libusb_get_device_address(devices[i])==address:
                rc=usb.libusb_open(devices[i],c.byref(self.handle)); break
        else: rc=-1
        usb.libusb_free_device_list(devices,1)
        if rc or not self.handle: usb.libusb_exit(self.ctx); raise RuntimeError('无法打开 USB 设备')
        rc=usb.libusb_claim_interface(self.handle,self.port)
        if rc: usb.libusb_close(self.handle); usb.libusb_exit(self.ctx); raise RuntimeError('无法取得 AT 接口：'+str(rc))
        try:
            for _ in range(200):
                if not self.read(100): break
            return self
        except Exception:
            self.__exit__(None,None,None); raise
    def __exit__(self,*args):
        try:
            if self.monitor:
                self.monitor_stop.set(); self.monitor.join()
            if self.monitor_error is None and not self.awaiting_terminal:
                if self.atr_mode == 0:
                    self.at('AT+ZCARDATR=0')
                if self.channel: self.at('AT+CCHC='+str(self.channel))
        finally:
            usb.libusb_release_interface(self.handle,self.port); usb.libusb_close(self.handle); usb.libusb_exit(self.ctx)
    def read(self, timeout):
        buf=c.create_string_buffer(4096); n=c.c_int()
        rc=usb.libusb_bulk_transfer(self.handle,self.port|0x80,buf,len(buf),c.byref(n),timeout)
        if rc not in (0,-7): raise RuntimeError('USB 读取失败：'+str(rc))
        data=buf.raw[:n.value]
        self._observe(data)
        return data
    def _observe(self,data):
        self.lines+=data
        while b'\n' in self.lines:
            line,self.lines=self.lines.split(b'\n',1)
            line=line.strip()
            if self.awaiting_terminal and re.fullmatch(rb'(?:OK|ERROR|\+(?:CME|CMS) ERROR(?::[^\r\n]*)?)', line):
                self.awaiting_terminal=False
            if self.sms_pending and line:
                if re.fullmatch(rb'[0-9a-fA-F]+', line) and len(line)%2 == 0:
                    pdu=bytes.fromhex(line.decode('ascii'))
                    length=self.sms_pending
                    self.sms_pending=False
                    if pdu and len(pdu)-1-pdu[0] == length:
                        if self.sms_event: self.sms_event(('direct', pdu))
                    else:
                        logging.warning('direct SMS PDU length does not match notification')
                    continue
                if not line.startswith((b'+CMTI:', b'+CUSD:', b'+CREG:', b'+CGREG:', b'+CEREG:', b'+ZUPCI:', b'+ZUEND:', b'+ZCARDATR:', b'+ZREFRESHIND:')):
                    self.sms_pending=False
            if line.startswith(b'+CMT:'):
                match=re.fullmatch(rb'\+CMT:\s*(?:"[^"]*"|[^,]*)\s*,\s*(\d+)\s*', line)
                self.sms_pending=int(match.group(1)) if match else False
                if not self.sms_pending:
                    logging.warning('unsupported direct SMS notification header')
                continue
            if line.startswith(b'+CMTI:') and self.sms_event:
                self.sms_event(('stored', line.decode('ascii')))
            if line.startswith(b'+CUSD:') and self.ussd_event:
                self.ussd_event(line.decode('ascii', 'replace'))
            if line.startswith(b'+ZREFRESHIND:'):
                print('疑似 SIM 刷新通知：' + line.decode('ascii', 'replace'), flush=True)
            if line.strip().startswith((b'+ZUPCI:', b'+ZUEND:')) and self.stk_event:
                self.stk_event(line.strip().decode('ascii'))
            match=re.fullmatch(rb'\s*\+ZCARDATR:\s*(?:[01]\s*,\s*)?"([0-9a-fA-F]+)"\s*',line)
            if match and len(match.group(1))%2 == 0:
                atr=bytes.fromhex(match.group(1).decode())
                if 2 <= len(atr) <= 33 and atr[0] in (0x3B,0x3F):
                    self.atr=atr
                    print('已读取 SIM ATR。',flush=True)
    def start_atr_notifications(self):
        try:
            response=self.at('AT+ZCARDATR?')
        except ATCommandError:
            self.atr_supported=False
            logging.warning('设备拒绝 ATR 查询；SIM ATR 将不可用')
        else:
            match=re.search(r'\+ZCARDATR:\s*([01])',response)
            if not match: raise RuntimeError('invalid ZCARDATR response')
            self.atr_mode=int(match.group(1))
            if self.atr_mode == 0:
                try:
                    self.at('AT+ZCARDATR=1')
                except ATCommandError:
                    self.atr_mode=None
                    logging.warning('设备拒绝 ATR 通知；继续按需查询 ATR')
                else:
                    if not self.atr: self.at('AT+ZCARDATR?')
        self.monitor=threading.Thread(target=self._monitor_atr,daemon=True)
        self.monitor.start()
    def _monitor_atr(self):
        try:
            while not self.monitor_stop.wait(0.05):
                with self.lock:
                    self.read(2)
        except RuntimeError as error:
            self.monitor_error = error
    def check_health(self):
        if self.monitor_error is not None:
            raise RuntimeError('USB AT 监听已停止') from self.monitor_error
    def at(self,command,timeout=10):
        with self.lock:
            return self._at(command,timeout)
    def get_atr(self):
        with self.lock:
            if not self.atr_supported:
                return None
            self.atr=None
            self._at('AT+ZCARDATR?')
            return self.atr
    def _at(self,command,timeout=10):
        if self.awaiting_terminal: raise RuntimeError('上一条 AT 命令尚未收到结束响应')
        wire=c.create_string_buffer((command+'\r').encode()); n=c.c_int()
        self.awaiting_terminal=True
        rc=usb.libusb_bulk_transfer(self.handle,self.port,wire,len(wire)-1,c.byref(n),2000)
        if rc or n.value != len(wire)-1:
            raise RuntimeError(f'USB 写入失败：{rc}，已写入 {n.value}/{len(wire)-1} 字节')
        out=b''; deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            out+=self.read(500)
            if AT_END.search(out): break
        text=out.decode('ascii','replace')
        if AT_END.search(out): self.awaiting_terminal=False
        if re.search(r'(?:^|\r?\n)(?:ERROR|\+(?:CME|CMS) ERROR(?::[^\r\n]*)?)\r?\n', text):
            raise ATCommandError('设备命令失败：'+text.strip())
        if not re.search(r'(?:^|\r?\n)OK\r?\n', text):
            raise RuntimeError('设备命令失败：'+text.strip())
        return text
    def _at_pdu(self, command, pdu):
        if self.awaiting_terminal: raise RuntimeError('上一条 AT 命令尚未收到结束响应')
        def write(data):
            wire=c.create_string_buffer(data); n=c.c_int()
            rc=usb.libusb_bulk_transfer(self.handle,self.port,wire,len(data),c.byref(n),2000)
            if rc or n.value != len(data):
                self.awaiting_terminal=True
                raise RuntimeError('USB 短信写入失败：'+str(rc))
        write((command+'\r').encode())
        out=b''; deadline=time.monotonic()+10
        while time.monotonic()<deadline and b'>' not in out and not AT_END.search(out):
            out+=self.read(500)
        if b'>' not in out:
            if not AT_END.search(out):
                self.awaiting_terminal=True
            raise RuntimeError('设备未提供短信输入提示：'+out.decode('ascii','replace').strip())
        write(pdu.hex().upper().encode()+b'\x1a')
        out=b''; deadline=time.monotonic()+120
        while time.monotonic()<deadline and not AT_END.search(out):
            out+=self.read(500)
        text=out.decode('ascii','replace')
        if AT_ERROR.search(out) or not AT_END.search(out):
            if not AT_END.search(out):
                self.awaiting_terminal=True
            raise RuntimeError('设备短信发送结果不明：'+text.strip())
        return text
    def apdu(self, apdu):
        data=apdu.hex().upper(); result=self.at(f'AT+CSIM={len(data)},{data},0')
        m=re.search(r'\+CSIM:\s*(\d+),"?([0-9a-fA-F]+)"?,(\d+)',result)
        if not m or int(m.group(1)) != len(m.group(2)) or m.group(3) != '0': raise RuntimeError('卡响应格式错误')
        res=bytes.fromhex(m.group(2))
        if len(res)<2: raise RuntimeError('卡响应过短')
        return res

