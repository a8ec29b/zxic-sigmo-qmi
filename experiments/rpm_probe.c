/* Read-only command experiment against an exclusively opened RPM 3. */
struct pollfd {int fd; short events,revents;};
static long sc(long n,long a,long b,long c,long d,long e,long f){register long r0 __asm__("r0")=a,r1 __asm__("r1")=b,r2 __asm__("r2")=c,r3 __asm__("r3")=d,r4 __asm__("r4")=e,r5 __asm__("r5")=f,r7 __asm__("r7")=n;__asm__ volatile("svc 0":"+r"(r0):"r"(r1),"r"(r2),"r"(r3),"r"(r4),"r"(r5),"r"(r7):"memory");return r0;}
static int len(const char *s){int n=0;while(s[n])n++;return n;}
static void out(const char *s){sc(4,1,(long)s,len(s),0,0,0);}
static int has(char *a,int n,const char *b){int m=len(b);for(int i=0;i+m<=n;i++){int j=0;while(j<m&&a[i+j]==b[j])j++;if(j==m)return 1;}return 0;}
void _start(void){
 const char *cmds[]={"AT+CPIN?\r\n","AT+ZSIM=?\r\n","AT+ZCARDATR?\r\n","AT+ZSIM=14,00A40000023F00,0\r\n","AT+CEREG?\r\n","AT+CGDCONT?\r\n"};
 long fd=sc(5,(long)"/dev/rpm3",2,0,0,0,0);if(fd<0){out("OPEN FAILED\n");sc(1,1,0,0,0,0,0);}
 sc(54,fd,0x40045201,0x2000,0,0,0);sc(54,fd,0x40045204,0,0,0,0);sc(54,fd,0x40045207,0,0,0,0);
 for(int i=0;i<6;i++){
  char buf[2048];int used=0;struct pollfd p={(int)fd,1,0};out("COMMAND ");out(cmds[i]);
  if(sc(4,fd,(long)cmds[i],len(cmds[i]),0,0,0)!=len(cmds[i])){out("WRITE FAILED\n");break;}
  while(used<(int)sizeof(buf)) {long r=sc(168,(long)&p,1,3000,0,0,0);if(r<=0){out("TIMEOUT\n");break;}r=sc(3,fd,(long)(buf+used),sizeof(buf)-used,0,0,0);if(r<=0){out("READ FAILED\n");break;}sc(4,1,(long)(buf+used),r,0,0,0);used+=r;if(has(buf,used,"OK")||has(buf,used,"ERROR"))break;}
 }
 sc(6,fd,0,0,0,0,0);sc(1,0,0,0,0,0,0);__builtin_unreachable();
}
