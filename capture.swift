// MacBridge capture helper: grabs a display with ScreenCaptureKit, encodes it
// as low-latency H.264 with VideoToolbox, and writes packets to stdout for
// agent.py to forward. agent.py compiles and starts it; it is not run by hand.
//
// stdout: packets of [1 byte 'K' key frame | 'P' other][uint32 BE length]
//         [uint16 BE milliseconds from screen update to encoded][Annex-B H.264]
//         (length counts the two latency bytes plus the H.264 data)
//         With --audio 1 also [1 byte 'A'][uint32 BE length][sound: 16-bit
//         little-endian stereo samples at 48 kHz] (macOS 13 or newer).
// stdin:  "k\n" asks for a key frame; end of input makes the helper exit.
// stderr: human-readable errors.
import CoreAudio
import CoreMedia
import CoreVideo
import Foundation
import ScreenCaptureKit
import VideoToolbox

func fail(_ message: String, code: Int32 = 1) -> Never {
    FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
    exit(code)
}

func note(_ message: String) {
    FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
}

struct Options {
    var width = 1440
    var height = 900
    var fps = 60
    var bitrate = 20_000_000
    var originX = 0
    var originY = 0
    var audio = 0  // 1: also capture what the Mac plays
    var test = 0  // encode this many generated frames instead of the screen
}

func parseOptions() -> Options {
    var o = Options()
    var args = Array(CommandLine.arguments.dropFirst())
    func value() -> Int {
        guard args.count >= 2, let v = Int(args[1]) else { fail("bad option \(args[0])", code: 2) }
        args.removeFirst(2)
        return v
    }
    while let name = args.first {
        switch name {
        case "--width": o.width = value()
        case "--height": o.height = value()
        case "--fps": o.fps = value()
        case "--bitrate": o.bitrate = value()
        case "--origin-x": o.originX = value()
        case "--origin-y": o.originY = value()
        case "--audio": o.audio = value()
        case "--test": o.test = value()
        default: fail("unknown option \(name)", code: 2)
        }
    }
    o.width = max(o.width & ~1, 64)  // 4:2:0 video needs even sizes
    o.height = max(o.height & ~1, 64)
    o.fps = min(max(o.fps, 1), 120)
    return o
}

func hostNow() -> CMTime { CMClockGetTime(CMClockGetHostTimeClock()) }

private let writeLock = NSLock()

/// Writes one whole packet to stdout; video and sound come from different threads.
func writeAll(_ bytes: [UInt8]) {
    writeLock.lock()
    defer { writeLock.unlock() }
    var done = 0
    while done < bytes.count {
        let n = bytes.withUnsafeBytes { write(1, $0.baseAddress! + done, bytes.count - done) }
        if n < 0 {
            if errno == EINTR { continue }
            exit(0)  // the agent went away
        }
        done += n
    }
}

/// Sends captured sound as an 'A' packet of 16-bit stereo samples.
func emitAudio(_ sample: CMSampleBuffer) {
    guard let format = CMSampleBufferGetFormatDescription(sample),
          let described = CMAudioFormatDescriptionGetStreamBasicDescription(format) else { return }
    let asbd = described.pointee
    let frames = CMSampleBufferGetNumSamples(sample)
    let channels = Int(asbd.mChannelsPerFrame)
    guard frames > 0, channels > 0, asbd.mBitsPerChannel == 32,
          asbd.mFormatFlags & kAudioFormatFlagIsFloat != 0 else { return }
    var needed = 0
    CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(
        sample, bufferListSizeNeededOut: &needed, bufferListOut: nil, bufferListSize: 0,
        blockBufferAllocator: nil, blockBufferMemoryAllocator: nil, flags: 0,
        blockBufferOut: nil)
    guard needed > 0 else { return }
    let raw = UnsafeMutableRawPointer.allocate(
        byteCount: needed, alignment: MemoryLayout<AudioBufferList>.alignment)
    defer { raw.deallocate() }
    let list = raw.bindMemory(to: AudioBufferList.self, capacity: 1)
    var block: CMBlockBuffer?
    guard CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(
        sample, bufferListSizeNeededOut: nil, bufferListOut: list, bufferListSize: needed,
        blockBufferAllocator: nil, blockBufferMemoryAllocator: nil,
        flags: kCMSampleBufferFlag_AudioBufferList_Assure16ByteAlignment,
        blockBufferOut: &block) == noErr else { return }
    let buffers = UnsafeMutableAudioBufferListPointer(list)
    let planar = asbd.mFormatFlags & kAudioFormatFlagIsNonInterleaved != 0
    var sources: [UnsafePointer<Float32>] = []  // where the left and right samples start
    var step = 1
    for side in 0..<2 {
        let channel = min(side, channels - 1)
        if planar {
            guard channel < buffers.count, let data = buffers[channel].mData,
                  Int(buffers[channel].mDataByteSize) >= frames * 4 else { return }
            sources.append(UnsafePointer(data.assumingMemoryBound(to: Float32.self)))
        } else {
            guard let data = buffers[0].mData,
                  Int(buffers[0].mDataByteSize) >= frames * channels * 4 else { return }
            sources.append(UnsafePointer(data.assumingMemoryBound(to: Float32.self)) + channel)
            step = channels
        }
    }
    let length = frames * 4
    var packet = [UInt8](repeating: 0, count: 5 + length)
    packet[0] = 0x41
    packet[1] = UInt8(length >> 24 & 255)
    packet[2] = UInt8(length >> 16 & 255)
    packet[3] = UInt8(length >> 8 & 255)
    packet[4] = UInt8(length & 255)
    var at = 5
    for frame in 0..<frames {
        for side in 0..<2 {
            let value = max(-1.0, min(1.0, sources[side][frame * step]))
            let whole = UInt16(bitPattern: Int16(value * 32767))
            packet[at] = UInt8(whole & 255)
            packet[at + 1] = UInt8(whole >> 8)
            at += 2
        }
    }
    writeAll(packet)
}

final class Encoder {
    private var session: VTCompressionSession!
    private let lock = NSLock()
    private var wantKey = true
    private let startCode: [UInt8] = [0, 0, 0, 1]

    init(_ o: Options) {
        var status = create(o, lowLatency: true)
        if status != noErr {
            note("low-latency encoder unavailable (\(status)), using the standard one")
            status = create(o, lowLatency: false)
        }
        guard status == noErr else { fail("could not create the H.264 encoder (\(status))", code: 4) }
        set(kVTCompressionPropertyKey_RealTime, kCFBooleanTrue)
        set(kVTCompressionPropertyKey_AllowFrameReordering, kCFBooleanFalse)
        set(kVTCompressionPropertyKey_ProfileLevel, kVTProfileLevel_H264_High_AutoLevel)
        set(kVTCompressionPropertyKey_AverageBitRate, o.bitrate as CFNumber)
        set(kVTCompressionPropertyKey_ExpectedFrameRate, o.fps as CFNumber)
        set(kVTCompressionPropertyKey_MaxKeyFrameInterval, 36000 as CFNumber)
        set(kVTCompressionPropertyKey_MaxKeyFrameIntervalDuration, 600 as CFNumber)
        // BT.601 is what decoders assume for untagged video, so use and tag it.
        set(kVTCompressionPropertyKey_YCbCrMatrix, kCVImageBufferYCbCrMatrix_ITU_R_601_4)
        set(kVTCompressionPropertyKey_ColorPrimaries, kCVImageBufferColorPrimaries_ITU_R_709_2)
        set(kVTCompressionPropertyKey_TransferFunction, kCVImageBufferTransferFunction_ITU_R_709_2)
        VTCompressionSessionPrepareToEncodeFrames(session)
    }

    private func create(_ o: Options, lowLatency: Bool) -> OSStatus {
        var spec: [CFString: Any] = [:]
        if lowLatency { spec[kVTVideoEncoderSpecification_EnableLowLatencyRateControl] = true }
        var made: VTCompressionSession?
        let status = VTCompressionSessionCreate(
            allocator: nil, width: Int32(o.width), height: Int32(o.height),
            codecType: kCMVideoCodecType_H264, encoderSpecification: spec as CFDictionary,
            imageBufferAttributes: nil, compressedDataAllocator: nil,
            outputCallback: nil, refcon: nil, compressionSessionOut: &made)
        if status == noErr { session = made }
        return status
    }

    private func set(_ key: CFString, _ value: CFTypeRef) {
        let status = VTSessionSetProperty(session, key: key, value: value)
        if status != noErr { note("encoder option \(key) not applied (\(status))") }
    }

    func requestKeyFrame() {
        lock.lock(); wantKey = true; lock.unlock()
    }

    /// `shown` is when the picture appeared on screen (host clock).
    func encode(_ buffer: CVPixelBuffer, shown: CMTime) {
        lock.lock(); let key = wantKey; wantKey = false; lock.unlock()
        let props: CFDictionary? = key ? [kVTEncodeFrameOptionKey_ForceKeyFrame: true] as CFDictionary : nil
        let status = VTCompressionSessionEncodeFrame(
            session, imageBuffer: buffer, presentationTimeStamp: hostNow(), duration: .invalid,
            frameProperties: props, infoFlagsOut: nil
        ) { [self] status, _, sample in
            guard status == noErr, let sample = sample else { return }
            emit(sample, shown: shown)
        }
        if status != noErr { note("encode failed (\(status))") }
    }

    func finish() {
        VTCompressionSessionCompleteFrames(session, untilPresentationTimeStamp: .invalid)
    }

    private func emit(_ sample: CMSampleBuffer, shown: CMTime) {
        guard let block = CMSampleBufferGetDataBuffer(sample) else { return }
        var key = true
        if let list = CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: false)
            as? [[CFString: Any]], let first = list.first,
            let notSync = first[kCMSampleAttachmentKey_NotSync] as? Bool {
            key = !notSync
        }
        var out = [UInt8]()
        var lengthSize: Int32 = 4
        if let format = CMSampleBufferGetFormatDescription(sample) {
            var count = 0
            CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                format, parameterSetIndex: 0, parameterSetPointerOut: nil,
                parameterSetSizeOut: nil, parameterSetCountOut: &count,
                nalUnitHeaderLengthOut: &lengthSize)
            if key {
                for i in 0..<count {
                    var pointer: UnsafePointer<UInt8>?
                    var size = 0
                    if CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                        format, parameterSetIndex: i, parameterSetPointerOut: &pointer,
                        parameterSetSizeOut: &size, parameterSetCountOut: nil,
                        nalUnitHeaderLengthOut: nil) == noErr, let pointer = pointer {
                        out += startCode
                        out += UnsafeBufferPointer(start: pointer, count: size)
                    }
                }
            }
        }
        let total = CMBlockBufferGetDataLength(block)
        var data = [UInt8](repeating: 0, count: total)
        guard CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: total,
                                         destination: &data) == noErr else { return }
        let n = Int(lengthSize)
        var at = 0
        while at + n <= total {  // length-prefixed NAL units -> start codes
            var size = 0
            for i in 0..<n { size = size << 8 | Int(data[at + i]) }
            at += n
            guard size > 0, at + size <= total else { break }
            out += startCode
            out += data[at..<at + size]
            at += size
        }
        let late = CMTimeGetSeconds(CMTimeSubtract(hostNow(), shown)) * 1000
        let ms = UInt16(min(max(late, 0), 65535))
        let length = UInt32(out.count + 2)
        var packet: [UInt8] = [key ? 0x4B : 0x50,
                               UInt8(length >> 24), UInt8(length >> 16 & 255),
                               UInt8(length >> 8 & 255), UInt8(length & 255),
                               UInt8(ms >> 8), UInt8(ms & 255)]
        packet += out
        writeAll(packet)
    }
}

final class Capture: NSObject, SCStreamOutput, SCStreamDelegate {
    private let encoder: Encoder
    private let queue = DispatchQueue(label: "macbridge.capture", qos: .userInteractive)
    private let soundQueue = DispatchQueue(label: "macbridge.sound", qos: .userInteractive)
    private var stream: SCStream?
    private var last: CVPixelBuffer?
    private var lastAt = DispatchTime.now()
    private var sharpen = 0
    private var timer: DispatchSourceTimer?

    init(encoder: Encoder) { self.encoder = encoder }

    func start(_ o: Options) async throws {
        let content = try await SCShareableContent.excludingDesktopWindows(
            false, onScreenWindowsOnly: true)
        guard let display = content.displays.first(where: {
            Int($0.frame.origin.x) == o.originX && Int($0.frame.origin.y) == o.originY
        }) ?? content.displays.first else { fail("no display to capture", code: 3) }
        let config = SCStreamConfiguration()
        config.width = o.width
        config.height = o.height
        config.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(o.fps))
        config.pixelFormat = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        config.colorMatrix = CGDisplayStream.yCbCrMatrix_ITU_R_601_4
        config.colorSpaceName = CGColorSpace.sRGB
        config.showsCursor = false  // the viewer draws its own pointer
        config.scalesToFit = true
        config.preservesAspectRatio = false
        config.queueDepth = 5
        var sound = false
        if o.audio != 0 {
            if #available(macOS 13.0, *) {
                config.capturesAudio = true
                config.sampleRate = 48000
                config.channelCount = 2
                config.excludesCurrentProcessAudio = true
                sound = true
            } else {
                note("sound needs macOS 13 or newer")
            }
        }
        let filter = SCContentFilter(display: display, excludingWindows: [])
        let stream = SCStream(filter: filter, configuration: config, delegate: self)
        try stream.addStreamOutput(self, type: .screen, sampleHandlerQueue: queue)
        if sound, #available(macOS 13.0, *) {
            do {
                try stream.addStreamOutput(self, type: .audio, sampleHandlerQueue: soundQueue)
                note("capturing sound")
            } catch {
                note("sound not available: \(error.localizedDescription)")
            }
        }
        try await stream.startCapture()
        self.stream = stream
        // A still screen sends no frames, so the last picture would stay as
        // soft as the encoder left it. Re-encode it a few times to sharpen it.
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + .milliseconds(100), repeating: .milliseconds(60))
        timer.setEventHandler { [self] in
            guard sharpen > 0, let last = last,
                  DispatchTime.now().uptimeNanoseconds - lastAt.uptimeNanoseconds > 90_000_000
            else { return }
            sharpen -= 1
            encoder.encode(last, shown: hostNow())
        }
        timer.resume()
        self.timer = timer
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sample: CMSampleBuffer,
                of type: SCStreamOutputType) {
        if #available(macOS 13.0, *), type == .audio {
            if sample.isValid { emitAudio(sample) }
            return
        }
        guard type == .screen, sample.isValid,
              let list = CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: false)
                as? [[SCStreamFrameInfo: Any]],
              let raw = list.first?[.status] as? Int,
              SCFrameStatus(rawValue: raw) == .complete,
              let buffer = CMSampleBufferGetImageBuffer(sample) else { return }
        encoder.encode(buffer, shown: CMSampleBufferGetPresentationTimeStamp(sample))
        last = buffer
        lastAt = DispatchTime.now()
        sharpen = 4
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        fail("screen capture stopped: \(error.localizedDescription)", code: 3)
    }
}

/// Encodes generated frames; checks the encoder without Screen Recording access.
func runTest(_ o: Options, encoder: Encoder) {
    let attrs = [kCVPixelBufferIOSurfacePropertiesKey: [:] as CFDictionary] as CFDictionary
    for i in 0..<o.test {
        var made: CVPixelBuffer?
        CVPixelBufferCreate(nil, o.width, o.height,
                            kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange, attrs, &made)
        guard let buffer = made else { fail("could not make a test frame", code: 4) }
        CVPixelBufferLockBaseAddress(buffer, [])
        let luma = CVPixelBufferGetBaseAddressOfPlane(buffer, 0)!.assumingMemoryBound(to: UInt8.self)
        let lumaStride = CVPixelBufferGetBytesPerRowOfPlane(buffer, 0)
        for y in 0..<o.height {
            for x in 0..<o.width {
                let box = x >= 40 + i * 8 && x < 240 + i * 8 && y >= 100 && y < 300
                luma[y * lumaStride + x] = box ? 235 : UInt8(16 + (x / 8 + y / 8) % 2 * 60 + x * 100 / o.width)
            }
        }
        let chroma = CVPixelBufferGetBaseAddressOfPlane(buffer, 1)!
        memset(chroma, 128, CVPixelBufferGetBytesPerRowOfPlane(buffer, 1) * (o.height / 2))
        CVPixelBufferUnlockBaseAddress(buffer, [])
        if i == o.test / 2 { encoder.requestKeyFrame() }
        encoder.encode(buffer, shown: hostNow())
        usleep(useconds_t(1_000_000 / o.fps))
    }
    encoder.finish()
    exit(0)
}

let options = parseOptions()
signal(SIGPIPE, SIG_IGN)
let encoder = Encoder(options)

if options.test > 0 {
    runTest(options, encoder: encoder)
}

Thread.detachNewThread {
    while let line = readLine() {
        if line.hasPrefix("k") { encoder.requestKeyFrame() }
    }
    exit(0)  // the agent closed our input: it is gone or done with us
}

let capture = Capture(encoder: encoder)
Task {
    do {
        try await capture.start(options)
        note("capturing \(options.width)x\(options.height) at up to \(options.fps) fps")
    } catch {
        fail("could not start screen capture: \(error.localizedDescription)", code: 3)
    }
}
dispatchMain()
