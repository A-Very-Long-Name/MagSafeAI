/*
 * Single-owner ACLC watchdog. No shell, configuration, environment-controlled
 * path, network, database, app or conversation access. The build pins the uid.
 * Input is one byte. Output is exactly 8 bytes (see magai/lamp.py).
 */
#include "device.h"
#include <sys/stat.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/file.h>
#include <arpa/inet.h>
#include <stdint.h>
#include <unistd.h>
#include <signal.h>
#include <poll.h>
#include <errno.h>
#include <string.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#include <fcntl.h>
#include <syslog.h>
#ifndef OWNER_UID
#error Build with a numeric user ID
#endif
_Static_assert(OWNER_UID>=500, "Login user required");
#define STR1(x) #x
#define STR(x) STR1(x)
#ifdef FAKE_DEVICE
#define BASE "sim"
#define LEASE_MS 950
#else
#define BASE "/private/var/run/local.magsafeai.guard." STR(OWNER_UID)
#define LEASE_MS 6000
#endif
#define SOCK BASE ".sock"
#define LOCK BASE ".lease"
#define PING 255
#define QUERY 254
enum {OK=0, DENIED, INVALID, IOERR, MISMATCH, NOCABLE, BUSY, TOOFAST, JOURNAL};
static volatile sig_atomic_t stop;
static int journal=-1, dirty, last=-1;
static uint64_t changed;
static void onstop(int sig) { (void)sig; stop=1; }
static uint64_t now(void) {
    struct timespec ts; clock_gettime(CLOCK_MONOTONIC,&ts);
    return (uint64_t)ts.tv_sec*1000+(uint64_t)ts.tv_nsec/1000000;
}
static int allowed(int op) { return op==0 || op==1 || op==3 || op==4 || op==6 || op==7; }
static int mark(void) {
    if (dirty) return 0;
    if (pwrite(journal,"1",1,0)!=1 || fsync(journal)) return -1;
    dirty=1; return 0;
}
static int change(int op,int *seen,int *did) {
    if (!allowed(op)) return INVALID;
    if (op && ms_cable()!=1) return NOCABLE;
    if (op && last==op && dirty) {
        *seen=ms_read();
        if (*seen<0) return IOERR;
        if (*seen==op) return OK;
    }
    if (op && now()-changed<70) return TOOFAST;
    if (op && mark()) return JOURNAL;
    *did=1; last=-1;
    if (ms_write(op)) return IOERR;
    changed=now();
    /* 00 is a release request. Firmware may immediately report the system
       colour; a stale custom value is not accepted as a successful release. */
    if (!op) usleep(100000);
    for (int k=0;k<12;k++) {
        if (k) usleep(10000);
        *seen=ms_read();
        if (*seen<0) return IOERR;
        if (*seen==op || (!op && (*seen==3 || *seen==4))) {
            last=op;
            if (!op && dirty) {
                if (ftruncate(journal,0)) return JOURNAL;
                dirty=0;
            }
            return OK;
        }
    }
    return MISMATCH;
}
static void release(void) {
    int seen=-1,did=0;
    for (int n=0;dirty && n<3;n++) {
        alarm(3);
        int rc=change(0,&seen,&did);
        alarm(0);
        if (!rc) {
            syslog(LOG_NOTICE,"MagSafeAI watchdog released ACLC readback=%02x",seen);
            break;
        }
        syslog(LOG_ERR,"MagSafeAI release failed rc=%d error=%08x",rc,ms_error());
        ms_close(); usleep(100000u<<n);
    }
    last=-1; ms_close();
}
static int send_status(int c,int result,int value,int cable,int did,uint32_t error) {
    uint8_t buf[8]={(uint8_t)result,(uint8_t)value,(uint8_t)cable,(uint8_t)did};
    error=htonl(error); memcpy(buf+4,&error,sizeof(error));
    return send(c,buf,sizeof(buf),MSG_DONTWAIT)==sizeof(buf)?0:-1;
}
static int serve_one(int c) {
    uint8_t op;
    if (recv(c,&op,1,MSG_DONTWAIT)!=1) return -1;
    int seen=-1, did=0, rc=OK;
    alarm(3);
    int cable=ms_cable();
    if (op==PING || op==QUERY) {
        seen=ms_read();
        if (seen<0) rc=IOERR;
        else if (dirty && cable!=1) rc=NOCABLE;
        else if (dirty && last>0 && seen!=last) rc=MISMATCH;
    } else rc=change(op,&seen,&did);
    alarm(0);
    uint32_t err=rc==IOERR?ms_error():0;
    if (rc && rc!=TOOFAST)
        syslog(LOG_WARNING,"MagSafeAI ACLC rejected status=%d error=%08x",rc,err);
    if (send_status(c,rc,seen,cable,did,err)) return -1;
    return rc==OK || rc==TOOFAST ? 0 : -1;
}
static int listener(void) {
    struct sockaddr_un a={.sun_family=AF_UNIX};
    _Static_assert(sizeof(SOCK)<=sizeof(a.sun_path),"Unix path too long");
    memcpy(a.sun_path,SOCK,sizeof(SOCK));
    int fd=socket(AF_UNIX,SOCK_STREAM,0);
    if (fd<0) return -1;
    struct stat st;
    if (!lstat(SOCK,&st)) {
        if (!S_ISSOCK(st.st_mode) || (st.st_uid!=OWNER_UID && st.st_uid!=geteuid()) || unlink(SOCK))
            return -1;
    } else if (errno!=ENOENT) return -1;
    if (bind(fd,(struct sockaddr *)&a,sizeof(a))) return -1;
#ifndef FAKE_DEVICE
    if (chown(SOCK,OWNER_UID,(gid_t)-1)) return -1;
#endif
    if (chmod(SOCK,0600) || listen(fd,4) || fcntl(fd,F_SETFL,O_NONBLOCK)) return -1;
    return fd;
}
int main(int argc,char **argv) {
    (void)argv;
    if (argc!=1) return 64;
#ifndef FAKE_DEVICE
    if (getuid()!=0 || geteuid()!=0) return 77;
#endif
    umask(077);
    signal(SIGTERM,onstop);signal(SIGINT,onstop);signal(SIGHUP,onstop);
    signal(SIGPIPE,SIG_IGN);signal(SIGALRM,SIG_DFL);
    openlog("local.magsafeai.guard",LOG_PID,LOG_DAEMON);
    journal=open(LOCK,O_RDWR|O_CREAT|O_NOFOLLOW|O_CLOEXEC,0600);
    struct stat st;
    if (journal<0 || flock(journal,LOCK_EX|LOCK_NB) || fstat(journal,&st) ||
        !S_ISREG(st.st_mode) || st.st_nlink!=1 || st.st_uid!=geteuid() || (st.st_mode&0077))
        return 73;
    dirty=st.st_size>0;
    if (dirty) release();
    int s=listener(), client=-1;
    if (s<0) return 71;
    uint64_t due=0;
    while (!stop) {
        struct pollfd fds[2]={{s,POLLIN,0},{client,POLLIN,0}};
        int wait=dirty?5000:30000;
        if (client>=0) {
            uint64_t t=now();
            if (t>=due) {
                if (dirty) syslog(LOG_WARNING,"MagSafeAI controller lease expired");
                close(client); client=-1; release(); continue;
            }
            wait=(int)(due-t);
        }
        int nfds=poll(fds,2,wait);
        if (stop) break;
        if (nfds<0) { if(errno==EINTR)continue; break; }
        if (!nfds && client<0 && dirty) {release();continue;}
        if (client>=0 && fds[1].revents) {
            if (!(fds[1].revents&POLLIN) || serve_one(client)) {
                close(client); client=-1; release();
            } else due=now()+(dirty?LEASE_MS:30000);
        }
        if (fds[0].revents & (POLLERR|POLLNVAL|POLLHUP)) break;
        if (fds[0].revents & POLLIN) {
            int c=accept(s,NULL,NULL);
            if (c<0) continue;
            uid_t uid=0;gid_t gid=0;
            if (getpeereid(c,&uid,&gid) || uid!=OWNER_UID) {
                send_status(c,DENIED,-1,-1,0,0); close(c); continue;
            }
            if (client>=0 || dirty) {
                send_status(c,BUSY,-1,-1,0,0); close(c); continue;
            }
            client=c; due=now()+LEASE_MS;
        }
    }
    if (client>=0) close(client);
    release(); close(s); unlink(SOCK); close(journal);
    return stop?0:1;
}
