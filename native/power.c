#include "device.h"
#include <CoreFoundation/CoreFoundation.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/ps/IOPowerSources.h>
#include <string.h>

static int flag(io_registry_entry_t port, CFStringRef name) {
    CFTypeRef x = IORegistryEntryCreateCFProperty(port, name, NULL, 0);
    if (!x) return -1;
    int v = CFEqual(x, kCFBooleanTrue) ? 1 : CFEqual(x,kCFBooleanFalse) ? 0 : -1;
    CFRelease(x);
    return v;
}

int ms_cable(void) {
    /* No inference from "on AC". USB-C PD can also supply AC. */
    io_service_t port = IOServiceGetMatchingService(kIOMainPortDefault,
                                                    IOServiceNameMatching("Port-MagSafe 3"));
    if (!port) {
        CFMutableDictionaryRef query = IOServiceMatching("AppleTCControllerType11");
        if (!query) return -1;
        const void *key = CFSTR("PortTypeDescription"), *value = CFSTR("MagSafe 3");
        CFDictionaryRef match = CFDictionaryCreate(NULL, &key, &value, 1,
                            &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
        CFDictionarySetValue(query, CFSTR(kIOPropertyMatchKey), match);
        CFRelease(match);
        port = IOServiceGetMatchingService(kIOMainPortDefault, query);
    }
    if (!port) return -1;
    int active = flag(port, CFSTR("ConnectionActive"));
    IOObjectRelease(port);
    if (active != 1) return active;
    io_service_t bat = IOServiceGetMatchingService(kIOMainPortDefault,
                                                  IOServiceMatching("AppleSmartBattery"));
    if (!bat) return -1;
    int connected = flag(bat, CFSTR("ExternalConnected"));
    IOObjectRelease(bat);
    return connected;
}
