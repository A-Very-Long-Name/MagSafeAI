#include "../native/device.h"
#include <stdio.h>
#include <unistd.h>
#include <stdint.h>
static int value=3;
int ms_cable(void) {return access("detached",F_OK)?1:0;}
int ms_open(void) {return 0;}
void ms_close(void) {}
int ms_read(void) {
    if(!access("hang",F_OK)) sleep(10);
    if(!access("readfail",F_OK)) return -1;
    return !access("mismatch",F_OK)?2:value;
}
uint32_t ms_error(void) {return 123;}
int ms_write(int op) {
    FILE *f=fopen("record","a");fprintf(f,"%d\n",op);fclose(f);
    if(!access("writefail",F_OK))return -1;
    value=op?op:3;return 0;
}
