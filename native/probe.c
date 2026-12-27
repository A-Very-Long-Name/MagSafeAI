#include "device.h"
#include <stdio.h>
int main(void) {
    int c=ms_cable(), v=ms_read();
    printf("{\"cable\":%d,\"aclc\":%d,\"error\":\"%08x\"}\n",c,v,ms_error());
    ms_close();
    return v<0;
}
