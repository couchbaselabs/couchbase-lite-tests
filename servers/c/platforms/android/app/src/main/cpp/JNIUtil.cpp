#include "JNIUtil.h"
#include <stdexcept>

namespace ts::jni {
    static JavaVM* g_JavaVM;
    static jclass g_FileDownloaderClass;
    static jmethodID g_DownloadMethod;
    static jclass g_DownloadExceptionClass;
    static jfieldID g_DownloadStatusField;
    static jfieldID g_DownloadRetryableField;

    JNIEnv* getJNIEnv(bool* didAttach) {
        if (!g_JavaVM) {
            return nullptr;
        }

        JNIEnv* env = nullptr;
        jint result = g_JavaVM->GetEnv(reinterpret_cast<void**>(&env), JNI_VERSION_1_6);

        if (result == JNI_OK) {
            if (didAttach) *didAttach = false;
            return env;
        }

        if (result == JNI_EDETACHED) {
            if (g_JavaVM->AttachCurrentThread(&env, nullptr) == 0) {
                if (didAttach) *didAttach = true;
                return env;
            }
        }
        return nullptr;
    }

    void detachCurrentThread() {
        if (g_JavaVM) {
            g_JavaVM->DetachCurrentThread();
        }
    }

    jclass fileDownloaderClass() {
        return g_FileDownloaderClass;
    }

    jmethodID fileDownloaderDownloadMethod() {
        return g_DownloadMethod;
    }

    jclass downloadExceptionClass() {
        return g_DownloadExceptionClass;
    }

    jfieldID downloadStatusField() {
        return g_DownloadStatusField;
    }

    jfieldID downloadRetryableField() {
        return g_DownloadRetryableField;
    }

    bool init(JNIEnv* env) {
        jclass localClass = env->FindClass("com/couchbase/lite/testserver/util/FileDownloader");
        if (!localClass) {
            return false;
        }

        g_FileDownloaderClass = reinterpret_cast<jclass>(env->NewGlobalRef(localClass));
        env->DeleteLocalRef(localClass);
        if (!g_FileDownloaderClass) {
            return false;
        }

        g_DownloadMethod = env->GetStaticMethodID(g_FileDownloaderClass, "download", "(Ljava/lang/String;Ljava/lang/String;)V");
        if (!g_DownloadMethod) {
            return false;
        }

        jclass localExceptionClass = env->FindClass("com/couchbase/lite/testserver/util/FileDownloader$DownloadException");
        if (!localExceptionClass) {
            return false;
        }

        g_DownloadExceptionClass = reinterpret_cast<jclass>(env->NewGlobalRef(localExceptionClass));
        env->DeleteLocalRef(localExceptionClass);
        if (!g_DownloadExceptionClass) {
            return false;
        }

        g_DownloadStatusField = env->GetFieldID(g_DownloadExceptionClass, "status", "I");
        g_DownloadRetryableField = env->GetFieldID(g_DownloadExceptionClass, "retryable", "Z");
        return (g_DownloadStatusField != nullptr && g_DownloadRetryableField != nullptr);
    }

    void cleanup() {
        JNIEnv* env = getJNIEnv();
        if (env && g_FileDownloaderClass) {
            env->DeleteGlobalRef(g_FileDownloaderClass);
        }
        if (env && g_DownloadExceptionClass) {
            env->DeleteGlobalRef(g_DownloadExceptionClass);
        }
        g_FileDownloaderClass = nullptr;
        g_DownloadMethod = nullptr;
        g_DownloadExceptionClass = nullptr;
        g_DownloadStatusField = nullptr;
        g_DownloadRetryableField = nullptr;
    }
}

extern "C"
JNIEXPORT jint JNICALL JNI_OnLoad(JavaVM* vm, void*) {
    ts::jni::g_JavaVM = vm;

    JNIEnv* env = ts::jni::getJNIEnv();
    if (!env) {
        return JNI_ERR;
    }

    if (!ts::jni::init(env)) {
        return JNI_ERR;
    }

    return JNI_VERSION_1_6;
}

extern "C"
JNIEXPORT void JNICALL JNI_OnUnload(JavaVM*, void*) {
    ts::jni::cleanup();
}