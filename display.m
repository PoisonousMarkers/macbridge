// MacBridge display helper: gives the Mac an extra, virtual display of a chosen
// size, so the picture can match the PC window instead of the Mac's own panel.
// agent.py compiles and starts it; it is not run by hand.
//
//   mbdisplay --width W --height H [--hidpi 1] [--mirror 1]
//
// --mirror 1 makes the Mac's other displays show the same picture as the new
// one, so the whole desktop takes the new size. Without it the new display is
// an extra one beside them.
//
// stdout: "id <display number>" once the display exists.
// stdin:  end of input removes the display (and the mirroring) and exits.
// stderr: human-readable errors.
//
// It uses CGVirtualDisplay, which is part of CoreGraphics but not in Apple's
// public headers, so its interface is declared here. If a future macOS changes
// it, this helper fails to build or start and the agent carries on without it.
#import <CoreGraphics/CoreGraphics.h>
#import <Foundation/Foundation.h>

@interface CGVirtualDisplayMode : NSObject
- (instancetype)initWithWidth:(NSUInteger)width
                       height:(NSUInteger)height
                  refreshRate:(CGFloat)refreshRate;
@end

@interface CGVirtualDisplaySettings : NSObject
@property(nonatomic, strong) NSArray<CGVirtualDisplayMode *> *modes;
@property(nonatomic) unsigned int hiDPI;
@end

@class CGVirtualDisplay;

@interface CGVirtualDisplayDescriptor : NSObject
@property(nonatomic, strong) dispatch_queue_t queue;
@property(nonatomic, strong) NSString *name;
@property(nonatomic) unsigned int maxPixelsWide;
@property(nonatomic) unsigned int maxPixelsHigh;
@property(nonatomic) CGSize sizeInMillimeters;
@property(nonatomic) unsigned int serialNum;
@property(nonatomic) unsigned int productID;
@property(nonatomic) unsigned int vendorID;
@property(nonatomic, copy) void (^terminationHandler)(id, CGVirtualDisplay *);
@end

@interface CGVirtualDisplay : NSObject
@property(readonly, nonatomic) CGDirectDisplayID displayID;
- (instancetype)initWithDescriptor:(CGVirtualDisplayDescriptor *)descriptor;
- (BOOL)applySettings:(CGVirtualDisplaySettings *)settings;
@end

static void fail(NSString *message) {
    fprintf(stderr, "%s\n", message.UTF8String);
    exit(1);
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        int width = 1920, height = 1080, hidpi = 0, mirror = 0;
        for (int i = 1; i + 1 < argc; i += 2) {
            NSString *name = [NSString stringWithUTF8String:argv[i]];
            int value = atoi(argv[i + 1]);
            if ([name isEqualToString:@"--width"]) width = value;
            else if ([name isEqualToString:@"--height"]) height = value;
            else if ([name isEqualToString:@"--hidpi"]) hidpi = value;
            else if ([name isEqualToString:@"--mirror"]) mirror = value;
            else fail([NSString stringWithFormat:@"unknown option %@", name]);
        }
        if (width < 640 || height < 480 || width > 7680 || height > 4320) fail(@"size out of range");
        if (NSClassFromString(@"CGVirtualDisplay") == nil) {
            fail(@"this macOS has no virtual display support");
        }
        int scale = hidpi ? 2 : 1;

        CGVirtualDisplayDescriptor *descriptor = [[CGVirtualDisplayDescriptor alloc] init];
        descriptor.queue = dispatch_get_main_queue();
        descriptor.name = @"MacBridge";
        descriptor.maxPixelsWide = (unsigned int)(width * scale);
        descriptor.maxPixelsHigh = (unsigned int)(height * scale);
        // About 110 points to the inch, like an ordinary desktop monitor.
        descriptor.sizeInMillimeters = CGSizeMake(width / 110.0 * 25.4, height / 110.0 * 25.4);
        descriptor.vendorID = 0x4D42;   // "MB"
        descriptor.productID = 0x0001;
        descriptor.serialNum = 0x0001;
        descriptor.terminationHandler = ^(id sender, CGVirtualDisplay *display) {
            exit(0);  // macOS took the display away
        };

        __attribute__((objc_precise_lifetime)) CGVirtualDisplay *display =
            [[CGVirtualDisplay alloc] initWithDescriptor:descriptor];
        if (display == nil) fail(@"macOS would not create the display");

        CGVirtualDisplaySettings *settings = [[CGVirtualDisplaySettings alloc] init];
        settings.hiDPI = hidpi ? 1 : 0;
        settings.modes = @[ [[CGVirtualDisplayMode alloc] initWithWidth:(NSUInteger)width
                                                                 height:(NSUInteger)height
                                                            refreshRate:60] ];
        if (![display applySettings:settings]) fail(@"macOS would not accept the display's size");
        CGDirectDisplayID made = display.displayID;

        // Give the window server a moment to bring the display up.
        [NSThread sleepForTimeInterval:0.8];

        if (mirror) {
            CGDirectDisplayID online[16];
            uint32_t count = 0;
            CGGetOnlineDisplayList(16, online, &count);
            CGDisplayConfigRef config = NULL;
            if (CGBeginDisplayConfiguration(&config) == kCGErrorSuccess) {
                for (uint32_t i = 0; i < count; i++) {
                    if (online[i] != made) CGConfigureDisplayMirrorOfDisplay(config, online[i], made);
                }
                // For this program only: it is undone when this helper exits.
                if (CGCompleteDisplayConfiguration(config, kCGConfigureForAppOnly) != kCGErrorSuccess) {
                    fprintf(stderr, "could not mirror the other displays\n");
                }
            }
        }

        printf("id %u\n", made);
        fflush(stdout);

        // Keep the display until the agent closes our input.
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
            char buffer[64];
            while (read(0, buffer, sizeof buffer) > 0) {
            }
            exit(0);
        });
        [[NSRunLoop mainRunLoop] run];
    }
    return 0;
}
