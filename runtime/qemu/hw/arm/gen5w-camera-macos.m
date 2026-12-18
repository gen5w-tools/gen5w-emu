/* SPDX-License-Identifier: GPL-2.0-or-later */
#include "qemu/osdep.h"
#include "qapi/error.h"
#include "qemu/error-report.h"
#include "gen5w-camera.h"
#import <AVFoundation/AVFoundation.h>

@interface Gen5WCameraCapture : NSObject <AVCaptureVideoDataOutputSampleBufferDelegate>
{
@public
    Gen5WCamera *camera;
    AVCaptureSession *session;
    AVCaptureVideoDataOutput *output;
    dispatch_queue_t sessionQueue;
    dispatch_queue_t sampleQueue;
}
@end

@implementation Gen5WCameraCapture
- (void)captureOutput:(AVCaptureOutput *)sender
    didOutputSampleBuffer:(CMSampleBufferRef)sample
    fromConnection:(AVCaptureConnection *)connection
{
    CVPixelBufferRef pixels = CMSampleBufferGetImageBuffer(sample);
    if (pixels && CVPixelBufferLockBaseAddress(pixels, kCVPixelBufferLock_ReadOnly) == kCVReturnSuccess) {
        gen5w_camera_submit_bgra(camera, CVPixelBufferGetBaseAddress(pixels),
                                 CVPixelBufferGetWidth(pixels),
                                 CVPixelBufferGetHeight(pixels),
                                 CVPixelBufferGetBytesPerRow(pixels));
        CVPixelBufferUnlockBaseAddress(pixels, kCVPixelBufferLock_ReadOnly);
    }
}
@end

void *gen5w_camera_macos_start(Gen5WCamera *camera, const char *device)
{
    @autoreleasepool {
        if ([AVCaptureDevice authorizationStatusForMediaType:AVMediaTypeVideo]
            != AVAuthorizationStatusAuthorized) {
            warn_report("Rear camera access is unavailable. Using the default image.");
            return NULL;
        }
        AVCaptureDevice *selected = *device
            ? [AVCaptureDevice deviceWithUniqueID:[NSString stringWithUTF8String:device]]
            : [AVCaptureDevice defaultDeviceWithMediaType:AVMediaTypeVideo];
        NSError *error = nil;
        AVCaptureDeviceInput *input = selected
            ? [AVCaptureDeviceInput deviceInputWithDevice:selected error:&error] : nil;
        if (!input) {
            warn_report("Cannot open rear camera: %s. Using the default image.",
                        error ? error.localizedDescription.UTF8String : "device not found");
            return NULL;
        }

        Gen5WCameraCapture *capture = [[Gen5WCameraCapture alloc] init];
        capture->camera = camera;
        capture->session = [[AVCaptureSession alloc] init];
        capture->output = [[AVCaptureVideoDataOutput alloc] init];
        capture->output.alwaysDiscardsLateVideoFrames = YES;
        capture->output.videoSettings = @{
            (NSString *)kCVPixelBufferPixelFormatTypeKey: @(kCVPixelFormatType_32BGRA)
        };
        if (![capture->session canAddInput:input] ||
            ![capture->session canAddOutput:capture->output]) {
            warn_report("Cannot configure the rear camera. Using the default image.");
            [capture->output release];
            [capture->session release];
            [capture release];
            return NULL;
        }

        if ([capture->session canSetSessionPreset:AVCaptureSessionPreset640x480]) {
            capture->session.sessionPreset = AVCaptureSessionPreset640x480;
        }
        [capture->session addInput:input];
        [capture->session addOutput:capture->output];
        capture->sessionQueue = dispatch_queue_create("org.gen5w.camera.session",
                                                       DISPATCH_QUEUE_SERIAL);
        capture->sampleQueue = dispatch_queue_create("org.gen5w.camera.samples",
                                                      DISPATCH_QUEUE_SERIAL);
        [capture->output setSampleBufferDelegate:capture queue:capture->sampleQueue];
        dispatch_async(capture->sessionQueue, ^{
            [capture->session startRunning];
            if (!capture->session.isRunning) {
                warn_report("Cannot start the rear camera. Using the default image.");
            }
        });
        return capture;
    }
}

void gen5w_camera_macos_stop(void *opaque)
{
    Gen5WCameraCapture *capture = opaque;

    if (capture) {
        @autoreleasepool {
            /* Wait for startup to finish and drain any queued samples. */
            dispatch_sync(capture->sessionQueue, ^{
                [capture->output setSampleBufferDelegate:nil queue:NULL];
                [capture->session stopRunning];
            });
            dispatch_sync(capture->sampleQueue, ^{});
            dispatch_release(capture->sampleQueue);
            dispatch_release(capture->sessionQueue);
            [capture->output release];
            [capture->session release];
            [capture release];
        }
    }
}
