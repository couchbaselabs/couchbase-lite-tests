//
//  FileDownloader.swift
//  TestServer
//
//  Created by Pasin Suriyentrakorn on 6/11/25.
//

import Foundation

struct FileDownloader {
    enum DownloadError: LocalizedError {
        case notFound(URL, attempt: Int = 1)
        case failed(String, retryable: Bool)

        var errorDescription: String? {
            switch self {
            case .notFound(let url, let attempt):
                return "Failed to download file from URL '\(url.absoluteString)' : 404 (attempt \(attempt))"
            case .failed(let message, _):
                return message
            }
        }

        var isRetryable: Bool {
            if case .failed(_, true) = self {
                return true
            }
            return false
        }
    }

    private static let maxBackoff: TimeInterval = 30
    private static let deadline: TimeInterval = 150

    static func download(url: URL, to path: String) throws {
        let start = Date()
        var backoff: TimeInterval = 1
        for attempt in 1... {
            do {
                try downloadOnce(url: url, to: path)
                return
            } catch let error as DownloadError where error.isRetryable {
                let wait = backoff * Double.random(in: 0.8...1.2)
                if Date().timeIntervalSince(start) + wait > deadline {
                    throw DownloadError.failed("\(error.localizedDescription) (attempt \(attempt))", retryable: true)
                }

                Log.log(level: .warning,
                        message: "\(error.localizedDescription) (attempt \(attempt)), retrying in \(Int(wait * 1000))ms")
                Thread.sleep(forTimeInterval: wait)
                backoff = min(backoff * 2, maxBackoff)
            } catch DownloadError.notFound(let url, _) {
                throw DownloadError.notFound(url, attempt: attempt)
            } catch let error as DownloadError {
                throw DownloadError.failed("\(error.localizedDescription) (attempt \(attempt))", retryable: false)
            }
        }
    }

    private static func downloadOnce(url: URL, to path: String) throws {
        let destUrl = URL(fileURLWithPath: path)
                
        let sema = DispatchSemaphore(value: 0)
        var caughtError: Error?
        let prefix = "Failed to download file from URL '\(url.absoluteString)' : "

        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForResource = 60
        let session = URLSession(configuration: config)
        let task = session.downloadTask(with: url) { location, response, err in
            defer {
                sema.signal()
            }
            
            if let err = err {
                caughtError = DownloadError.failed(prefix + err.localizedDescription, retryable: true)
                return
            }
            
            let status = (response as? HTTPURLResponse)?.statusCode ?? 0
            if status == 404 {
                caughtError = DownloadError.notFound(url)
                return
            }
            if status != 200 {
                let body = location.flatMap { try? String(contentsOf: $0, encoding: .utf8) } ?? ""
                let bodyText = body.isEmpty ? "" : " (response body: \(body.prefix(200)))"
                caughtError = DownloadError.failed(prefix + "\(status)" + bodyText,
                                                   retryable: status == 408 || status == 429 || status >= 500)
                return
            }

            guard let location = location else {
                caughtError = DownloadError.failed(prefix + "No file location returned", retryable: true)
                return
            }
            
            do {
                try FileManager.default.moveItem(at: location, to: destUrl)
            } catch {
                caughtError = DownloadError.failed(prefix + error.localizedDescription, retryable: false)
            }
        }
        
        task.resume()
        sema.wait()
        session.finishTasksAndInvalidate()
                    
        if let error = caughtError {
            throw error
        }
    }
}
