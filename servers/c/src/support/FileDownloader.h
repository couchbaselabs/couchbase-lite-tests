#pragma once

#include <stdexcept>
#include <string>

namespace ts::support {
    class DownloadError : public std::runtime_error {
    public:
        DownloadError(const std::string& message, bool retryable, int status = 0)
            : std::runtime_error(message), _retryable(retryable), _status(status) {}

        bool retryable() const { return _retryable; }

        /// The HTTP status of the failed response, or 0 if there was no response.
        int status() const { return _status; }

    private:
        bool _retryable;
        int _status;
    };

    class FileDownloader {
    public:
        /// Makes one attempt and throws DownloadError on failure. destinationPath only appears once complete.
        static void download(const std::string& url, const std::string& destinationPath);

    private:
        static bool isRetryableStatus(int status) {
            return status == 0 || status == 408 || status == 429 || status >= 500;
        }

        static std::string failureMessage(const std::string& url, const std::string& reason,
                                          const std::string& body = "") {
            auto message = "Failed to download file from URL '" + url + "' : " + reason;
            if (!body.empty()) {
                message += " (response body: " + truncateUtf8(body, 200) + ")";
            }
            return message;
        }

        static std::string truncateUtf8(const std::string& text, size_t maxChars) {
            size_t chars = 0;
            for (size_t i = 0; i < text.size(); i++) {
                // Count only lead bytes, so the cut never lands inside a multi-byte character
                if ((static_cast<unsigned char>(text[i]) & 0xC0) != 0x80 && chars++ == maxChars) {
                    return text.substr(0, i);
                }
            }
            return text;
        }
    };
}