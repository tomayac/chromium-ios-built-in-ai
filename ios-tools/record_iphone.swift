// Copyright 2026 Google LLC
// SPDX-License-Identifier: Apache-2.0
//
// Records the screen of a USB-connected iPhone, as QuickTime's movie
// recording does, for App Review videos and device tests.
//
//   swift ios-tools/record_iphone.swift <out-dir>
//
// Writes <out-dir>/seg-100.mov, and continues in seg-101.mov and so on
// whenever the capture restarts, which it does when the iPhone's screen
// changes format. Stops on Ctrl-C, or when <out-dir>/stop appears. Join the
// segments with ffmpeg's concat demuxer.

import AVFoundation
import CoreMediaIO
import Foundation

// Lets AVFoundation see iOS devices' screens as capture devices.
var allowScreenCapture = CMIOObjectPropertyAddress(
  mSelector: CMIOObjectPropertySelector(kCMIOHardwarePropertyAllowScreenCaptureDevices),
  mScope: CMIOObjectPropertyScope(kCMIOObjectPropertyScopeGlobal),
  mElement: CMIOObjectPropertyElement(kCMIOObjectPropertyElementMain))
var allow: UInt32 = 1
CMIOObjectSetPropertyData(
  CMIOObjectID(kCMIOObjectSystemObject), &allowScreenCapture, 0, nil,
  UInt32(MemoryLayout<UInt32>.size), &allow)

let outDir = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
try FileManager.default.createDirectory(at: outDir, withIntermediateDirectories: true)
let stopFile = outDir.appendingPathComponent("stop").path
var segment = 100
var stopping = false

func segmentURL() -> URL {
  outDir.appendingPathComponent(String(format: "seg-%03d.mov", segment))
}

func findDevice() -> AVCaptureDevice? {
  AVCaptureDevice.DiscoverySession(
    deviceTypes: [.external], mediaType: .muxed, position: .unspecified
  ).devices.first { $0.modelID.contains("iOS") }
}

var found: AVCaptureDevice?
for _ in 0..<20 {
  found = findDevice()
  if found != nil { break }
  RunLoop.main.run(until: Date().addingTimeInterval(1))
}
guard let device = found else {
  print("No iPhone screen to record. Connect and unlock it.")
  exit(1)
}
print("Recording \(device.localizedName).")

class Delegate: NSObject, AVCaptureFileOutputRecordingDelegate {
  func fileOutput(
    _ output: AVCaptureFileOutput, didFinishRecordingTo url: URL,
    from connections: [AVCaptureConnection], error: Error?
  ) {
    print("Finished \(url.lastPathComponent)")
    if stopping { exit(0) }
    // The capture stopped on its own: continue in the next segment.
    segment += 1
    output.startRecording(to: segmentURL(), recordingDelegate: self)
  }
}

let session = AVCaptureSession()
session.addInput(try AVCaptureDeviceInput(device: device))
let output = AVCaptureMovieFileOutput()
session.addOutput(output)
session.startRunning()
// Recording before frames arrive fails with "Cannot Record".
RunLoop.main.run(until: Date().addingTimeInterval(3))
try? FileManager.default.removeItem(atPath: stopFile)
let delegate = Delegate()
output.startRecording(to: segmentURL(), recordingDelegate: delegate)

func stop() {
  stopping = true
  output.stopRecording()
}
signal(SIGINT, SIG_IGN)
let interrupt = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
interrupt.setEventHandler(handler: stop)
interrupt.resume()
Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { _ in
  if FileManager.default.fileExists(atPath: stopFile) {
    try? FileManager.default.removeItem(atPath: stopFile)
    stop()
  }
}
RunLoop.main.run()
