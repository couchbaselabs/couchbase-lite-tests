#include "FileDownloader.h"
#include <filesystem>
#include <stdexcept>

#if defined(_WIN32)
#include <cstdint>
#include <fstream>
#include <memory>
#include <windows.h>
#include <wininet.h>
#pragma comment(lib, "wininet.lib")
#elif defined(__ANDROID__)
#include <JNIUtil.h>
#elif defined(__linux__)
#include <fstream>
#include <ixwebsocket/IXHttpClient.h>
#endif

namespace ts::support {
#if defined(_WIN32)
    namespace {
        struct InternetHandleCloser {
            void operator()(HINTERNET handle) const { InternetCloseHandle(handle); }
        };
        using InternetHandle = std::unique_ptr<void, InternetHandleCloser>;
    }
#endif

    void FileDownloader::download(const std::string &url, const std::string &destinationPath) {
        auto partPath = destinationPath + ".part";
#if defined(_WIN32)
        auto winError = [&url](const std::string &call) {
            return DownloadError(failureMessage(url, call + " error " + std::to_string(GetLastError())), true);
        };

        InternetHandle session{InternetOpenA("CBL-C-TestServer", INTERNET_OPEN_TYPE_PRECONFIG, nullptr, nullptr, 0)};
        if (!session) {
            throw winError("InternetOpen");
        }
        DWORD connectTimeout = 10000;
        DWORD receiveTimeout = 60000;
        InternetSetOptionA(session.get(), INTERNET_OPTION_CONNECT_TIMEOUT, &connectTimeout, sizeof(connectTimeout));
        InternetSetOptionA(session.get(), INTERNET_OPTION_RECEIVE_TIMEOUT, &receiveTimeout, sizeof(receiveTimeout));

        InternetHandle request{InternetOpenUrlA(session.get(), url.c_str(), nullptr, 0,
                                                INTERNET_FLAG_RELOAD | INTERNET_FLAG_NO_CACHE_WRITE, 0)};
        if (!request) {
            throw winError("InternetOpenUrl");
        }

        DWORD status = 0;
        DWORD size = sizeof(status);
        if (!HttpQueryInfoA(request.get(), HTTP_QUERY_STATUS_CODE | HTTP_QUERY_FLAG_NUMBER, &status, &size, nullptr)) {
            throw winError("HttpQueryInfo");
        }

        char buffer[8192];
        DWORD read = 0;
        if (status != 200) {
            std::string body;
            if (InternetReadFile(request.get(), buffer, sizeof(buffer), &read)) {
                body.assign(buffer, read);
            }
            throw DownloadError(failureMessage(url, std::to_string(status), body), isRetryableStatus((int)status),
                                (int)status);
        }

        DWORD contentLength = 0;
        size = sizeof(contentLength);
        bool hasContentLength = HttpQueryInfoA(request.get(), HTTP_QUERY_CONTENT_LENGTH | HTTP_QUERY_FLAG_NUMBER,
                                               &contentLength, &size, nullptr);

        std::ofstream outFile(partPath, std::ios::binary);
        if (!outFile.is_open()) {
            throw DownloadError("Unable to save downloaded file at " + partPath, false);
        }
        uint64_t total = 0;
        do {
            if (!InternetReadFile(request.get(), buffer, sizeof(buffer), &read)) {
                throw winError("InternetReadFile");
            }
            outFile.write(buffer, read);
            if (!outFile) {
                throw DownloadError("Unable to write downloaded file at " + partPath, false);
            }
            total += read;
        } while (read > 0);
        outFile.close();
        if (!outFile) {
            throw DownloadError("Unable to write downloaded file at " + partPath, false);
        }
        if (hasContentLength && total != contentLength) {
            throw DownloadError(failureMessage(url, "received " + std::to_string(total) + " of " +
                                                    std::to_string(contentLength) + " bytes"), true);
        }
#elif defined(__ANDROID__)
        // To avoid depending on TLS libraries like OpenSSL at the NDK level,
        // use JNI to delegate the file download to the Java FileDownloader implementation.
        bool didAttach = false;
        JNIEnv* env = ts::jni::getJNIEnv(&didAttach);
        if (!env) {
            throw std::runtime_error("Cannot get JNI environment");
        }

        jclass cls = ts::jni::fileDownloaderClass();
        jmethodID mid = ts::jni::fileDownloaderDownloadMethod();
        if (!cls || !mid) {
            throw std::runtime_error("FileDownloader JNI references not initialized");
        }

        jstring jurl = env->NewStringUTF(url.c_str());
        jstring jdest = env->NewStringUTF(partPath.c_str());
        env->CallStaticVoidMethod(cls, mid, jurl, jdest);

        env->DeleteLocalRef(jurl);
        env->DeleteLocalRef(jdest);

        jboolean hasError = env->ExceptionCheck();
        std::string reason = "Java exception";
        int status = 0;
        bool retryable = true;
        if (hasError) {
            jthrowable ex = env->ExceptionOccurred();
            env->ExceptionDescribe();
            env->ExceptionClear();
            if (env->IsInstanceOf(ex, ts::jni::downloadExceptionClass())) {
                status = env->GetIntField(ex, ts::jni::downloadStatusField());
                retryable = env->GetBooleanField(ex, ts::jni::downloadRetryableField());
            }
            jclass throwableCls = env->FindClass("java/lang/Throwable");
            jmethodID toString = env->GetMethodID(throwableCls, "toString", "()Ljava/lang/String;");
            auto jmsg = (jstring)env->CallObjectMethod(ex, toString);
            if (jmsg && !env->ExceptionCheck()) {
                const char* chars = env->GetStringUTFChars(jmsg, nullptr);
                reason = chars;
                env->ReleaseStringUTFChars(jmsg, chars);
            }
            env->ExceptionClear();
            env->DeleteLocalRef(jmsg);
            env->DeleteLocalRef(throwableCls);
            env->DeleteLocalRef(ex);
        }

        if (didAttach) {
            ts::jni::detachCurrentThread();
        }

        if (hasError) {
            throw DownloadError(failureMessage(url, reason), retryable, status);
        }
#elif defined(__linux__)
        ix::HttpClient httpClient;

        ix::SocketTLSOptions tlsOptions;
        tlsOptions.caFile = "SYSTEM";
        httpClient.setTLSOptions(tlsOptions);

        auto args = httpClient.createRequest(url);
        args->connectTimeout = 10;
        args->transferTimeout = 60;
        auto response = httpClient.get(url, args);
        if (response->statusCode != 200) {
            auto reason = response->statusCode == 0 ? response->errorMsg : std::to_string(response->statusCode);
            throw DownloadError(failureMessage(url, reason, response->body),
                                isRetryableStatus(response->statusCode), response->statusCode);
        }
        // ix keeps the 200 status and returns the partial body when the body read fails
        if (response->errorCode != ix::HttpErrorCode::Ok) {
            auto reason = response->errorMsg.empty() ? "incomplete response body" : response->errorMsg;
            throw DownloadError(failureMessage(url, reason), true);
        }

        std::ofstream outFile(partPath, std::ios::binary);
        if (!outFile.is_open()) {
            throw DownloadError("Unable to save downloaded file at " + partPath, false);
        }
        outFile << response->body;
        outFile.close();
        if (!outFile) {
            throw DownloadError("Unable to write downloaded file at " + partPath, false);
        }
#else
        throw DownloadError(failureMessage(url, "Unsupported Platform"), false);
#endif
        std::filesystem::rename(partPath, destinationPath);
    }
}