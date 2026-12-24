import AppKit
import CoreGraphics
import Foundation
import ImageIO
import Vision

struct BoundingBoxInfo: Codable {
    let x: Double
    let y: Double
    let width: Double
    let height: Double
}

struct LineResult: Codable {
    let text: String
    let confidence: Float
    let box: BoundingBoxInfo
}

struct ImageOCRResult: Codable {
    let path: String
    let text: String
    let lines: [LineResult]
    let error: String?
}

struct OCRBatchOutput: Codable {
    let results: [ImageOCRResult]
}

private func isCJKCharacter(_ scalar: Unicode.Scalar) -> Bool {
    let v = scalar.value
    return (0x4E00...0x9FFF).contains(v)
        || (0x3400...0x4DBF).contains(v)
        || (0x3000...0x303F).contains(v)
        || (0xFF00...0xFFEF).contains(v)
}

private func joinRowFragments(_ fragments: [String]) -> String {
    guard let first = fragments.first else { return "" }
    var combined = first
    for next in fragments.dropFirst() {
        let trimmedNext = next.trimmingCharacters(in: .whitespaces)
        if trimmedNext.isEmpty { continue }
        if combined.isEmpty {
            combined = trimmedNext
            continue
        }
        if let lastScalar = combined.unicodeScalars.last,
           let firstScalar = trimmedNext.unicodeScalars.first,
           (isCJKCharacter(lastScalar) && isCJKCharacter(firstScalar)) {
            combined += trimmedNext
        } else {
            combined += " " + trimmedNext
        }
    }
    return combined
}

private func loadCGImage(at path: String) -> CGImage? {
    let url = URL(fileURLWithPath: path)
    if let source = CGImageSourceCreateWithURL(url as CFURL, nil),
       let cgImage = CGImageSourceCreateImageAtIndex(source, 0, nil) {
        return cgImage
    }
    guard let nsImage = NSImage(contentsOf: url) else {
        return nil
    }
    var rect = NSRect(origin: .zero, size: nsImage.size)
    return nsImage.cgImage(forProposedRect: &rect, context: nil, hints: nil)
}

private func sortAndGroupObservations(_ observations: [VNRecognizedTextObservation]) -> [LineResult] {
    struct RawItem {
        let text: String
        let confidence: Float
        let box: CGRect
    }

    let rawItems: [RawItem] = observations.compactMap { obs in
        guard let candidate = obs.topCandidates(1).first else { return nil }
        let text = candidate.string.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return nil }
        return RawItem(text: text, confidence: candidate.confidence, box: obs.boundingBox)
    }

    guard !rawItems.isEmpty else { return [] }

    // Vision boundingBox origin is bottom-left: larger y means higher on the page.
    let sortedByY = rawItems.sorted { a, b in
        if abs(a.box.midY - b.box.midY) > 0.001 {
            return a.box.midY > b.box.midY
        }
        return a.box.origin.x < b.box.origin.x
    }

    var rows: [[RawItem]] = []
    for item in sortedByY {
        var placed = false
        for i in rows.indices {
            let ref = rows[i][0]
            let avgHeight = (ref.box.height + item.box.height) * 0.5
            let tolerance = max(avgHeight * 0.55, 0.012)
            let rowCenterY = rows[i].map { $0.box.midY }.reduce(0, +) / CGFloat(rows[i].count)
            if abs(item.box.midY - rowCenterY) <= tolerance {
                rows[i].append(item)
                placed = true
                break
            }
        }
        if !placed {
            rows.append([item])
        }
    }

    // Re-sort rows top-to-bottom by average midY.
    rows.sort { r1, r2 in
        let y1 = r1.map { $0.box.midY }.reduce(0, +) / CGFloat(r1.count)
        let y2 = r2.map { $0.box.midY }.reduce(0, +) / CGFloat(r2.count)
        return y1 > y2
    }

    return rows.map { row in
        let ordered = row.sorted { $0.box.origin.x < $1.box.origin.x }
        let text = joinRowFragments(ordered.map { $0.text })
        let avgConfidence = ordered.map { $0.confidence }.reduce(0, +) / Float(ordered.count)
        let minX = ordered.map { $0.box.minX }.min() ?? 0
        let minY = ordered.map { $0.box.minY }.min() ?? 0
        let maxX = ordered.map { $0.box.maxX }.max() ?? 0
        let maxY = ordered.map { $0.box.maxY }.max() ?? 0
        return LineResult(
            text: text,
            confidence: avgConfidence,
            box: BoundingBoxInfo(
                x: Double(minX),
                y: Double(minY),
                width: Double(maxX - minX),
                height: Double(maxY - minY)
            )
        )
    }
}

private func recognizeImage(at path: String) -> ImageOCRResult {
    guard FileManager.default.fileExists(atPath: path) else {
        return ImageOCRResult(path: path, text: "", lines: [], error: "file not found")
    }
    guard let cgImage = loadCGImage(at: path) else {
        return ImageOCRResult(path: path, text: "", lines: [], error: "failed to decode image")
    }

    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["zh-Hans", "zh-Hant", "en-US"]
    request.usesLanguageCorrection = true

    let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
    do {
        try handler.perform([request])
    } catch {
        return ImageOCRResult(path: path, text: "", lines: [], error: error.localizedDescription)
    }

    let observations = request.results ?? []
    let lines = sortAndGroupObservations(observations)
    let fullText = lines.map { $0.text }.joined(separator: "\n")
    return ImageOCRResult(path: path, text: fullText, lines: lines, error: nil)
}

private func parseArguments() -> (paths: [String], workers: Int) {
    let args = Array(CommandLine.arguments.dropFirst())
    var paths: [String] = []
    var workers = max(2, min(4, ProcessInfo.processInfo.activeProcessorCount))
    var i = 0
    while i < args.count {
        let arg = args[i]
        if arg == "--stdin" {
            while let line = readLine(strippingNewline: true) {
                let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
                if !trimmed.isEmpty {
                    paths.append(trimmed)
                }
            }
        } else if arg == "--file-list" {
            if i + 1 < args.count {
                let listPath = args[i + 1]
                i += 1
                if let content = try? String(contentsOfFile: listPath, encoding: .utf8) {
                    for line in content.split(whereSeparator: \.isNewline) {
                        let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
                        if !trimmed.isEmpty {
                            paths.append(trimmed)
                        }
                    }
                } else {
                    fputs("Error: failed to read file list: \(listPath)\n", stderr)
                    exit(2)
                }
            } else {
                fputs("Error: --file-list requires a path\n", stderr)
                exit(2)
            }
        } else if arg == "--help" || arg == "-h" {
            fputs("Usage: ocr_vision [--stdin] [--file-list <path>] [--workers <n>] [image1 image2 ...]\n", stderr)
            exit(0)
        } else if arg == "--workers" {
            if i + 1 < args.count, let value = Int(args[i + 1]), value > 0 {
                workers = value
                i += 1
            } else {
                fputs("Error: --workers requires a positive integer\n", stderr)
                exit(2)
            }
        } else {
            paths.append(arg)
        }
        i += 1
    }
    return (paths, workers)
}

let parsed = parseArguments()
let imagePaths = parsed.paths
if imagePaths.isEmpty {
    fputs("Usage: ocr_vision [--stdin] [--file-list <path>] [--workers <n>] [image1 image2 ...]\n", stderr)
    exit(1)
}

let resultLock = NSLock()
var rawResults = [ImageOCRResult?](repeating: nil, count: imagePaths.count)
let queue = OperationQueue()
queue.maxConcurrentOperationCount = parsed.workers
for (index, path) in imagePaths.enumerated() {
    queue.addOperation {
        let result = recognizeImage(at: path)
        resultLock.lock()
        rawResults[index] = result
        resultLock.unlock()
    }
}
queue.waitUntilAllOperationsAreFinished()
let results = imagePaths.enumerated().map { index, path in
    rawResults[index] ?? ImageOCRResult(path: path, text: "", lines: [], error: "ocr task failed")
}
let output = OCRBatchOutput(results: results)

let encoder = JSONEncoder()
encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
do {
    let data = try encoder.encode(output)
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data("\n".utf8))
} catch {
    fputs("Error encoding JSON: \(error.localizedDescription)\n", stderr)
    exit(3)
}
