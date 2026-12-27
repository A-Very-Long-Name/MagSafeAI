/* macOS Apple Silicon, one validated ui8 key. Based on this Mac's earlier
 * device.c. No client-controlled key, length, IOKit selector or command. */
#include "device.h"
#include <IOKit/IOKitLib.h>
#include <stddef.h>
#include <string.h>

typedef struct {
    uint32_t key;
    uint8_t version[6], reserved[2], limits[16];
    struct { uint32_t size, type; uint8_t flags; } info;
    uint8_t result, status, command;
    uint32_t index;
    uint8_t bytes[32];
} Packet;
_Static_assert(sizeof(Packet)==80 && offsetof(Packet, bytes)==48, "Bad SMC ABI");
static io_connect_t smc = IO_OBJECT_NULL;
static uint32_t error;
uint32_t ms_error(void) { return error; }

static int call(uint8_t cmd, uint8_t value, Packet *out) {
    Packet in = {.key=0x41434c43, .command=cmd}; /* ACLC */
    if (cmd!=9) in.info.size=1;
    in.bytes[0]=value;
    size_t n=sizeof(*out);
    memset(out,0,n);
    kern_return_t rc=IOConnectCallStructMethod(smc,2,&in,sizeof(in),out,&n);
    error = rc ? (uint32_t)rc : n!=sizeof(*out) ? 0xfa000001U :
        out->result ? (0xfa001000U | out->result) : 0;
    return error ? -1 : 0;
}
void ms_close(void) {
    if (smc) { IOServiceClose(smc); smc=IO_OBJECT_NULL; }
}
int ms_open(void) {
    if (smc) return 0;
    io_service_t service=IOServiceGetMatchingService(kIOMainPortDefault,IOServiceMatching("AppleSMC"));
    if (!service) { error=0xfa000002U; return -1; }
    error=(uint32_t)IOServiceOpen(service,mach_task_self(),0,&smc);
    IOObjectRelease(service);
    if (error) { smc=IO_OBJECT_NULL; return -1; }
    Packet info;
    if (call(9,0,&info) || info.info.size!=1 || info.info.type!=0x75693820) {
        if (!error) error=0xfa000003U;
        ms_close();
        return -1;
    }
    return 0;
}
int ms_read(void) {
    Packet out;
    return ms_open() || call(5,0,&out) ? -1 : out.bytes[0];
}
int ms_write(int value) {
    switch(value) {
        case 0: case 1: case 3: case 4: case 6: case 7: break;
        default: error=0xfa000004U; return -1;
    }
    Packet out;
    return ms_open() || call(6,(uint8_t)value,&out) ? -1 : 0;
}
