/* Read-only structural adapter for one desktop application. No key or mouse
 * events, AX setters, screen recording, network, AXValue or chat text. Only
 * fixed input placeholders and small command buttons can be compared. No
 * observed text or full URL is emitted. Requires a separate, optional TCC grant.
 */
#import <Cocoa/Cocoa.h>
#import <ApplicationServices/ApplicationServices.h>
#include <unistd.h>
#include <poll.h>
#include <time.h>

static double clockNow(void) {return clock_gettime_nsec_np(CLOCK_UPTIME_RAW)*1e-9;}
static id get(AXUIElementRef e, NSString *key) {
    CFTypeRef out=NULL;
    if(!e || AXUIElementCopyAttributeValue(e,(__bridge CFStringRef)key,&out))return nil;
    return CFBridgingRelease(out);
}
static NSArray *attributes(AXUIElementRef e, NSArray *keys) {
    CFArrayRef out=NULL;
    if(AXUIElementCopyMultipleAttributeValues(e,(__bridge CFArrayRef)keys,0,&out))return nil;
    return CFBridgingRelease(out);
}
static BOOL element(id x){return x && CFGetTypeID((__bridge CFTypeRef)x)==AXUIElementGetTypeID();}
static NSArray *array(id v){return [v isKindOfClass:NSArray.class]?v:@[];}
static NSString *string(id v){return [v isKindOfClass:NSString.class]?v:@"";}
static BOOL readSize(id obj,CGSize *s){
    return obj && CFGetTypeID((__bridge CFTypeRef)obj)==AXValueGetTypeID() &&
            AXValueGetValue((__bridge AXValueRef)obj,kAXValueCGSizeType,s);
}
static BOOL readPoint(id obj,CGPoint *pt){
    return obj && CFGetTypeID((__bridge CFTypeRef)obj)==AXValueGetTypeID() &&
            AXValueGetValue((__bridge AXValueRef)obj,kAXValueCGPointType,pt);
}
static NSURL *url(id raw){
    if([raw isKindOfClass:NSURL.class])return raw;
    return [raw isKindOfClass:NSString.class]?[NSURL URLWithString:raw]:nil;
}
static BOOL allowed(NSURL *u){
    NSString *s=u.scheme.lowercaseString;
    if([s isEqual:@"app"] || [s isEqual:@"codex"])return YES;
    return [s isEqual:@"https"] &&
          [@[@"chatgpt.com",@"chat.openai.com"] containsObject:u.host.lowercaseString?:@""];
}
static NSString *session(NSURL *u){
    if(!allowed(u))return @"";
    NSArray *p=u.pathComponents;
    if(p.count<2)return @"";
    NSString *kind=p.count==2?u.host:p[p.count-2];
    if(![@[@"threads",@"local",@"c"] containsObject:kind?:@""])return @"";
    NSString *value=p.lastObject;
    if([value hasPrefix:@"local-chatgpt:"])value=[value substringFromIndex:14];
    return [[NSUUID alloc] initWithUUIDString:value].UUIDString.lowercaseString?:@"";
}
typedef struct {
    int nodes,web,classes,fields,buttons,hit,limit,editorAt,depth;
    BOOL root,normal,reply,other,send,next,skip,update,submit,conflict;
    double until;
    CGPoint origin;
    CGSize window;
    CGPoint skipAt,actionAt;
} Stats;
static BOOL classesContain(NSArray *names,NSString *name){
    for(id raw in names){
        NSString *v=string(raw);
        if([v isEqual:name] || ([v containsString:@" "] &&
            [[v componentsSeparatedByString:@" "] containsObject:name]))return YES;
    }
    return NO;
}
static BOOL matches(NSString *s, NSArray *labels){
    return s.length && s.length<=32 && [labels containsObject:s];
}
static void action(AXUIElementRef e,Stats *s,CGPoint pos){
    // Command labels only, never option selections, text values or question bodies.
    for(NSString *key in @[@"AXTitle",@"AXDescription"]){
        NSString *label=string(get(e,key));
        if(!label.length)continue;
        if(matches(label,@[@"Skip",@"跳过",@"略過",@"跳過"])) {s->skip=YES;s->skipAt=pos;}
        else if(matches(label,@[@"Send",@"发送",@"傳送",@"發送",@"送出"])) {s->send=YES;s->actionAt=pos;}
        else if(matches(label,@[@"Next",@"下一步",@"下一题",@"下一題"])) {s->next=YES;s->actionAt=pos;}
        else if(matches(label,@[@"Send update",@"发送更新",@"傳送更新",@"發送更新"]))s->update=YES;
        else if(matches(label,@[@"Submit",@"Continue",@"提交",@"继续",@"繼續"]))s->submit=YES;
        break;
    }
}
static void visit(AXUIElementRef e,Stats *s, int depth,BOOL inWeb,BOOL panel,NSString *__strong *route){
    // Nested Work controls can sit more than 34 levels below AXWindow.
    // One overly deep branch should never truncate its siblings.
    if(depth>84)return;
    if(s->nodes>=540||clockNow()>=s->until){s->limit=1;return;}
    if(depth>s->depth)s->depth=depth;
    @autoreleasepool {
        s->nodes++;
        NSArray *items=attributes(e,@[@"AXRole",@"AXDOMClassList",@"AXDOMIdentifier",@"AXChildren"]);
        if(items.count!=4)return;
        NSString *role=string(items[0]);
        if(!role.length || [@[@"AXStaticText",@"AXLink",@"AXImage",@"AXMenu",@"AXMenuBar",
            @"AXHeading",@"AXRow",@"AXOutline",@"AXTable",@"AXRadioButton",@"AXCheckBox",
            @"AXListBox",@"AXScrollBar",@"AXTabGroup",@"AXToolbar"] containsObject:role])return;
        if([role isEqual:@"AXWebArea"]){
            if(inWeb)return; // No embedded frames, browser content or other websites.
            NSURL *doc=url(get(e,@"AXURL"));
            if(doc.scheme.length && !allowed(doc))return;
            NSString *value=session(doc);
            if(value.length){
                if((*route).length && ![value isEqual:*route])s->conflict=YES;
                else *route=value;
            }
            inWeb=YES;s->web++;
        }
        NSArray *classes=array(items[1]);
        if(!classes.count && string(items[1]).length)classes=@[items[1]];
        if(classes.count)s->classes++;
        if(inWeb && classesContain(classes,@"@container/request-card")){panel=YES;s->root=YES;}
        if(inWeb && !panel && (classesContain(classes,@"markdown")||
            classesContain(classes,@"group/turn")||classesContain(classes,@"group/message")||
            classesContain(classes,@"whitespace-pre-wrap")||classesContain(classes,@"prose")))return;
        if([role isEqual:@"AXTextField"]||[role isEqual:@"AXTextArea"]||[role isEqual:@"AXComboBox"]){
            if(!inWeb)return;
            s->fields++;
            NSString *hint=string(get(e,@"AXPlaceholderValue"));
            if(matches(hint,@[@"Reply…",@"Reply...",@"回复…",@"回覆…"]))s->reply=YES;
            if(matches(hint,@[@"Or write your own response",@"或自行撰写回复",@"或自行撰寫回覆",@"或自行輸入回覆"]))s->other=YES;
            if(!panel&&([string(items[2]) isEqual:@"prompt-textarea"]||
                         classesContain(classes,@"ProseMirror"))){
                s->normal=YES;
                if(!s->editorAt)s->editorAt=s->nodes;
            }
            return;
        }
        if([role isEqual:@"AXButton"]){
            if(!inWeb)return;
            s->buttons++;
            // Only inspect fixed footer commands inside the dedicated request
            // container. Other buttons (including answer options) are ignored.
            if(!panel || !classesContain(classes,@"shrink-0"))return;
            NSArray *bounds=attributes(e,@[@"AXPosition",@"AXSize"]);
            CGSize size;CGPoint point;
            if(bounds.count!=2||!readPoint(bounds[0],&point)||!readSize(bounds[1],&size))return;
            if(size.width<26||size.width>204||size.height<15||size.height>64)return;
            if(point.y<s->origin.y||point.y>=s->origin.y+s->window.height)return;
            if(point.x<s->origin.x||point.x>=s->origin.x+s->window.width)return;
            s->hit++;
            action(e,s,point);
            return;
        }
        NSArray *children=array(items[3]);NSUInteger n=0;
        // The composer is near the end. Never walk the full message history.
        for(id child in children.reverseObjectEnumerator){
            if(++n>64 || s->limit || (s->root && s->skip && (s->send||s->next)))break;
            if(s->editorAt && !s->root && s->nodes-s->editorAt>132)break;
            if(element(child))visit((__bridge AXUIElementRef)child,s,depth+1,inWeb,panel,route);
        }
    }
}
static NSDictionary *scan(BOOL probe){
    BOOL trusted=AXIsProcessTrusted();
    NSTimeInterval start=clockNow();
    NSMutableDictionary *result=[@{@"trusted":@(trusted),@"time":@(NSDate.date.timeIntervalSince1970)} mutableCopy];
    if(!trusted||!probe)return result;
    NSArray *apps=[NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.openai.codex"];
    NSRunningApplication *app=apps.count==1?apps.firstObject:nil;
    if(!app || app.terminated || app.processIdentifier<=0)return result;
    NSString *path=app.bundleURL.path.stringByResolvingSymlinksInPath;
    if(![path isEqual:@"/Applications/ChatGPT.app"]&&![path isEqual:@"/Applications/Codex.app"])return result;
    NSDictionary *sessionInfo=CFBridgingRelease(CGSessionCopyCurrentDictionary());
    if([sessionInfo[@"CGSSessionScreenIsLocked"] boolValue] ||
        [sessionInfo[@"kCGSessionOnConsoleKey"] isEqual:@NO])return result;
    result[@"pid"]=@(app.processIdentifier);
    AXUIElementRef target=AXUIElementCreateApplication(app.processIdentifier);
    AXUIElementSetMessagingTimeout(target,.10);
    NSArray *windows=array(get(target,@"AXWindows"));
    NSMutableArray *observations=[NSMutableArray array];
    int count=0;
    for(id item in windows){
        if(!element(item))continue;
        AXUIElementRef win=(__bridge AXUIElementRef)item;
        AXUIElementSetMessagingTimeout(win,.10);
        Stats s={.until=MIN(start+.60,clockNow()+.29)};
        if(!readSize(get(win,@"AXSize"),&s.window)||s.window.width<220||s.window.height<160)continue;
        count++;
        if(clockNow()>s.until || count>5 || !readPoint(get(win,@"AXPosition"),&s.origin))continue;
        NSString *route=session(url(get(win,@"AXDocument")));
        visit(win,&s,0,NO,NO,&route);
        BOOL pair=s.skip&&(s.send||s.next)&&fabs(s.skipAt.y-s.actionAt.y)<10 &&
                  s.actionAt.x>s.skipAt.x&&s.actionAt.x-s.skipAt.x<=210;
        NSDictionary *row=@{@"route":s.conflict?@"":(route?:@""),@"conflict":@(s.conflict),
            @"web":@(s.web),@"nodes":@(s.nodes),@"classes":@(s.classes),@"fields":@(s.fields),
            @"buttons":@(s.buttons),@"matched_bounds":@(s.hit),@"limited":@((BOOL)(s.limit!=0)),@"depth":@(s.depth),
            @"root":@(s.root),@"composer":@(s.normal),@"reply":@(s.reply),@"other":@(s.other),
            @"send":@(s.send),@"next":@(s.next),@"skip":@(s.skip),@"update":@(s.update),
            @"submit":@(s.submit),@"pair":@(pair)};
        [observations addObject:row];
    }
    CFRelease(target);
    result[@"windows"]=@(count);
    result[@"rows"]=observations;
    result[@"ms"]=@(round((clockNow()-start)*1e4)/10);
    return result;
}
static void sendStatus(BOOL full){
    @autoreleasepool{
        NSData *data=[NSJSONSerialization dataWithJSONObject:scan(full) options:0 error:nil];
        if(data){fwrite(data.bytes,1,data.length,stdout);putchar('\n');fflush(stdout);}
    }
}
int main(int argc,char **argv){
    @autoreleasepool {
        if(argc!=2)return 64;
        if(!strcmp(argv[1],"--authorize")){
            NSDictionary *options=@{(__bridge NSString *)kAXTrustedCheckOptionPrompt:@YES};
            AXIsProcessTrustedWithOptions((__bridge CFDictionaryRef)options);
            [[NSRunLoop currentRunLoop] runUntilDate:[NSDate dateWithTimeIntervalSinceNow:.4]];
            return 0;
        }
        if(!strcmp(argv[1],"--permission")){sendStatus(NO);return 0;}
        if(strcmp(argv[1],"--observe"))return 64;
        struct pollfd fd={STDIN_FILENO,POLLIN,0};
        sendStatus(NO);
        while(poll(&fd,1,30000)>0){
            unsigned char data[16];ssize_t n=read(STDIN_FILENO,data,sizeof(data));
            if(n<=0||memchr(data,'Q',(size_t)n))break;
            sendStatus(memchr(data,'S',(size_t)n)!=NULL);
        }
    }
    return 0;
}
