/* One-port experiment only: requires exclusive RPM 3 and ttyGS1 access. */
struct pollfd {int fd; short events,revents;};
struct termios {unsigned int iflag,oflag,cflag,lflag;unsigned char line,cc[19];};
static long sc(long n,long a,long b,long c,long d,long e,long f){register long r0 __asm__("r0")=a,r1 __asm__("r1")=b,r2 __asm__("r2")=c,r3 __asm__("r3")=d,r4 __asm__("r4")=e,r5 __asm__("r5")=f,r7 __asm__("r7")=n;__asm__ volatile("svc 0":"+r"(r0):"r"(r1),"r"(r2),"r"(r3),"r"(r4),"r"(r5),"r"(r7):"memory");return r0;}
static void out(const char *s,int n){sc(4,1,(long)s,n,0,0,0);}
void _start(void){
 struct termios t;struct pollfd p[2];char buf[2048];
 long at=sc(5,(long)"/dev/rpm3",2,0,0,0,0),usb=sc(5,(long)"/dev/ttyGS1",2,0,0,0,0);
 if(at<0||usb<0){out("OPEN FAILED\n",12);sc(1,1,0,0,0,0,0);}
 sc(54,at,0x40045201,0x2000,0,0,0);sc(54,at,0x40045204,0,0,0,0);sc(54,at,0x40045207,0,0,0,0);
 if(sc(54,usb,0x5401,(long)&t,0,0,0)<0){out("TCGETS FAILED\n",14);sc(1,2,0,0,0,0,0);}
 t.iflag=0;t.oflag=0;t.lflag=0;t.cflag|=0x880;t.cc[5]=0;t.cc[6]=1;
 if(sc(54,usb,0x5402,(long)&t,0,0,0)<0){out("TCSETS FAILED\n",14);sc(1,2,0,0,0,0,0);}
 p[0]=(struct pollfd){(int)at,1,0};p[1]=(struct pollfd){(int)usb,1,0};out("READY\n",6);
 while(1){long r=sc(168,(long)p,2,10000,0,0,0);if(r<0)break;for(int i=0;i<2;i++)if(p[i].revents&1){long n=sc(3,p[i].fd,(long)buf,sizeof(buf),0,0,0);if(n<=0)goto end;long done=0;while(done<n){r=sc(4,p[1-i].fd,(long)(buf+done),n-done,0,0,0);if(r<=0)goto end;done+=r;}}}
end:out("STOPPED\n",8);sc(1,0,0,0,0,0,0);__builtin_unreachable();
}
