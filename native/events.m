/* Passive event source. Never examines titles, chat text, selection or pixels.
 * FSEvents is filtered locally; only the affected source name crosses stdout.
 * AX is optional and reads only AXDocument on the focused app window. */
#import <Cocoa/Cocoa.h>
#import <CoreServices/CoreServices.h>
#import <ApplicationServices/ApplicationServices.h>
#import <IOKit/ps/IOPowerSources.h>
#import <unistd.h>
#import "device.h"

static BOOL sleeping,locked,watching;
static NSString *stateDir, *catalogDir, *logDir, *configFile;
static FSEventStreamRef stream;
static dispatch_source_t control;
static const NSString *bundle=@"com.openai.codex";
static void emit(NSDictionary *value) {
    NSData *d=[NSJSONSerialization dataWithJSONObject:value options:0 error:nil];
    if (d) {fwrite(d.bytes,1,d.length,stdout); putchar('\n');fflush(stdout);}
}
static NSString *document(pid_t pid) {
    if (!AXIsProcessTrusted()) return @"";
    AXUIElementRef app=AXUIElementCreateApplication(pid);
    AXUIElementSetMessagingTimeout(app,.12);
    CFTypeRef win=NULL,ref=NULL;
    if (!AXUIElementCopyAttributeValue(app,kAXFocusedWindowAttribute,&win) && win &&
        CFGetTypeID(win)==AXUIElementGetTypeID()) {
        AXUIElementSetMessagingTimeout((AXUIElementRef)win,.12);
        AXUIElementCopyAttributeValue((AXUIElementRef)win,kAXDocumentAttribute,&ref);
    }
    if(win)CFRelease(win);
    CFRelease(app);
    if (!ref)return @"";
    id obj=CFBridgingRelease(ref);
    NSURL *u=[obj isKindOfClass:NSURL.class]?obj:
             [obj isKindOfClass:NSString.class]?[NSURL URLWithString:obj]:nil;
    BOOL local=[@[@"codex",@"app"] containsObject:u.scheme.lowercaseString?:@""];
    BOOL web=[u.scheme.lowercaseString isEqual:@"https"] &&
             [@[@"chatgpt.com",@"chat.openai.com"] containsObject:u.host.lowercaseString?:@""];
    if (!local && !web) return @"";
    NSArray *p=u.pathComponents;
    if (p.count<2) return @"";
    NSString *kind=p.count==2?u.host:p[p.count-2];
    if(![@[@"threads",@"local",@"c"] containsObject:kind?:@""]) return @"";
    NSString *idStr=p.lastObject;
    if([idStr hasPrefix:@"local-chatgpt:"])idStr=[idStr substringFromIndex:14];
    return [[NSUUID alloc] initWithUUIDString:idStr].UUIDString.lowercaseString?:@"";
}
static void sample(NSString *reason,BOOL detailed) {
    @autoreleasepool {
        NSWorkspace *ws=[NSWorkspace sharedWorkspace];
        NSArray *apps=[NSRunningApplication runningApplicationsWithBundleIdentifier:(NSString *)bundle];
        NSRunningApplication *a=apps.count==1?apps.firstObject:nil;
        pid_t pid=a?a.processIdentifier:0;
        BOOL front=a && a.active && ws.frontmostApplication.processIdentifier==pid && !a.hidden;
        NSDictionary *session=CFBridgingRelease(CGSessionCopyCurrentDictionary());
        BOOL hidden=locked || sleeping || [session[@"CGSSessionScreenIsLocked"] boolValue] ||
                    [session[@"kCGSessionOnConsoleKey"] isEqual:@NO];
        int count=0,visible=0;
        uint32_t top=0;
        if(front && !hidden && detailed) {
            NSArray *windows=CFBridgingRelease(CGWindowListCopyWindowInfo(
                kCGWindowListOptionAll|kCGWindowListExcludeDesktopElements,kCGNullWindowID));
            for(NSDictionary *w in windows){
                if([w[(__bridge NSString *)kCGWindowOwnerPID] intValue]!=pid ||
                   [w[(__bridge NSString *)kCGWindowLayer] intValue]!=0 ||
                   [w[(__bridge NSString *)kCGWindowAlpha] doubleValue]<.1)continue;
                CGRect rect=CGRectZero;
                if(!CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)
                    w[(__bridge NSString *)kCGWindowBounds],&rect) ||
                    rect.size.height<160 || rect.size.width<220)continue;
                count++;
                if([w[(__bridge NSString *)kCGWindowIsOnscreen] boolValue]){
                    if(!top)top=[w[(__bridge NSString *)kCGWindowNumber] unsignedIntValue];
                    visible++;
                }
            }
        }
        NSString *exact=(front && !hidden && detailed && visible)?document(pid):@"";
        emit(@{@"type":@"sample",@"reason":reason,@"pid":@(pid),
               @"start":@(a.launchDate.timeIntervalSince1970),@"front":@(front && !hidden),
               @"sleep":@(sleeping),@"locked":@(hidden),@"windows":@(count),
               @"visible":@(visible),@"top":@(top),@"exact":exact,@"ax":@(AXIsProcessTrusted()),
               @"cable":@(ms_cable()),@"watch":@(watching),@"detailed":@(detailed),
               @"time":@(NSDate.date.timeIntervalSince1970)});
    }
}
static void power(void *unused) {(void)unused;sample(@"power",YES);}
static void changes(ConstFSEventStreamRef ref,void *ctx,size_t n,void *paths,
                    const FSEventStreamEventFlags masks[],const FSEventStreamEventId ids[]) {
    (void)ref;(void)ctx;(void)ids;
    @autoreleasepool{
        NSArray *list=(__bridge NSArray *)paths;
        NSMutableSet *keys=[NSMutableSet set];
        for(size_t i=0;i<n;i++){
            if(masks[i]&(kFSEventStreamEventFlagMustScanSubDirs | kFSEventStreamEventFlagRootChanged)){
                [keys addObject:@"all"];continue;
            }
            NSString *p=list[i], *base=p.lastPathComponent;
            if([p isEqual:configFile]){[keys addObject:@"config"];continue;}
            if([p hasPrefix:logDir] && [base hasPrefix:@"codex-desktop-"] && [base hasSuffix:@".log"]){
                [keys addObject:@"log"];continue;
            }
            if(![p hasPrefix:stateDir])continue;
            if([base hasSuffix:@"-shm"])continue;
            if([p hasPrefix:catalogDir] && [base hasPrefix:@"codex.db"])[keys addObject:@"catalog"];
            else if([base hasPrefix:@".codex-global-state.sqlite"])[keys addObject:@"global"];
            else if([base hasPrefix:@"state_5.sqlite"] || [base hasPrefix:@"thread_history_1.sqlite"])
                [keys addObject:@"local"];
        }
        if(keys.count)emit(@{@"type":@"change",@"from":keys.allObjects});
    }
}
int main(int argc, char **argv) {
    @autoreleasepool{
        if(argc==2 && !strcmp(argv[1],"--once")){sample(@"once",YES);return 0;}
        if(argc!=3)return 64;
        NSString *home=NSHomeDirectory();
        stateDir=[[NSString stringWithUTF8String:argv[1]] stringByStandardizingPath];
        configFile=[[NSString stringWithUTF8String:argv[2]] stringByStandardizingPath];
        catalogDir=[stateDir stringByAppendingPathComponent:@"sqlite"];
        logDir=[home stringByAppendingPathComponent:@"Library/Logs/com.openai.codex"];
        NSArray *paths=@[stateDir,logDir,configFile.stringByDeletingLastPathComponent];
        stream=FSEventStreamCreate(NULL,changes,NULL,(__bridge CFArrayRef)paths,
                kFSEventStreamEventIdSinceNow,.16,kFSEventStreamCreateFlagUseCFTypes|
                kFSEventStreamCreateFlagFileEvents|kFSEventStreamCreateFlagWatchRoot);
        if(stream){
            FSEventStreamSetDispatchQueue(stream,dispatch_get_main_queue());
            watching=FSEventStreamStart(stream);
        }
        NSNotificationCenter *nc=NSWorkspace.sharedWorkspace.notificationCenter;
        NSDictionary *notifications=@{
            NSWorkspaceWillSleepNotification:@"sleep",NSWorkspaceDidWakeNotification:@"wake",
            NSWorkspaceSessionDidResignActiveNotification:@"lock",
            NSWorkspaceSessionDidBecomeActiveNotification:@"unlock",
            NSWorkspaceDidActivateApplicationNotification:@"focus",
            NSWorkspaceDidDeactivateApplicationNotification:@"blur",
            NSWorkspaceDidLaunchApplicationNotification:@"launch",
            NSWorkspaceDidTerminateApplicationNotification:@"exit",
            NSWorkspaceDidHideApplicationNotification:@"hide",
            NSWorkspaceDidUnhideApplicationNotification:@"show",
            NSWorkspaceActiveSpaceDidChangeNotification:@"space"};
        for(NSString *name in notifications){
            [nc addObserverForName:name object:nil queue:nil usingBlock:^(NSNotification *note){
                NSString *why=notifications[name];
                NSRunningApplication *a=note.userInfo[NSWorkspaceApplicationKey];
                if(a && ![a.bundleIdentifier isEqual:bundle])return;
                if([why isEqual:@"sleep"])sleeping=YES;
                if([why isEqual:@"wake"])sleeping=NO;
                if([why isEqual:@"lock"])locked=YES;
                if([why isEqual:@"unlock"])locked=NO;
                sample(why,YES);
            }];
        }
        for(NSString *name in @[@"com.apple.screenIsLocked",@"com.apple.screenIsUnlocked"]){
            [[NSDistributedNotificationCenter defaultCenter] addObserverForName:name object:nil queue:nil
                usingBlock:^(NSNotification *note){
                    locked=[note.name isEqual:@"com.apple.screenIsLocked"];
                    sample(locked?@"lock":@"unlock",YES);
                }];
        }
        CFRunLoopSourceRef ps=IOPSNotificationCreateRunLoopSource(power,NULL);
        if(ps)CFRunLoopAddSource(CFRunLoopGetMain(),ps,kCFRunLoopDefaultMode);
        control=dispatch_source_create(DISPATCH_SOURCE_TYPE_READ,STDIN_FILENO,0,dispatch_get_main_queue());
        dispatch_source_set_event_handler(control,^{
            char data[128]; ssize_t n=read(STDIN_FILENO,data,sizeof(data));
            if(n<=0){CFRunLoopStop(CFRunLoopGetMain());return;}
            sample(@"poll",memchr(data,'S',(size_t)n)!=NULL);
        });
        dispatch_resume(control);
        sample(@"start",YES);CFRunLoopRun();
        if(stream){if(watching)FSEventStreamStop(stream);FSEventStreamInvalidate(stream);FSEventStreamRelease(stream);}
        if(ps)CFRelease(ps);
        return 0;
    }
}
