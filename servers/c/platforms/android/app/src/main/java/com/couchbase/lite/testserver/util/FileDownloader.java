package com.couchbase.lite.testserver.util;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.IOException;
import java.io.UncheckedIOException;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.stream.Collectors;

public class FileDownloader {
    // Any other IOException is a network error, which is retryable
    public static final class DownloadException extends IOException {
        private static final long serialVersionUID = 1L;

        // 0 if there was no HTTP response
        public final int status;
        public final boolean retryable;

        DownloadException(int status, boolean retryable, String message) {
            super(message);
            this.status = status;
            this.retryable = retryable;
        }
    }

    public static void download(String url, String destinationPath) throws IOException {
        HttpURLConnection connection = (HttpURLConnection) new URL(url).openConnection();
        connection.setConnectTimeout(60_000);
        connection.setReadTimeout(60_000);
        connection.setRequestMethod("GET");

        try {
            int responseCode = connection.getResponseCode();
            if (responseCode != HttpURLConnection.HTTP_OK) {
                String body = readErrorBody(connection);
                boolean retryable = responseCode == 408 || responseCode == 429 || responseCode >= 500;
                throw new DownloadException(responseCode, retryable, responseCode + " " +
                        connection.getResponseMessage() + (body.isEmpty() ? "" : " (response body: " + body + ")"));
            }

            File file = new File(destinationPath);
            FileOutputStream fileOutput;
            try {
                fileOutput = new FileOutputStream(file);
            } catch (IOException e) {
                throw new DownloadException(0, false, "Unable to save downloaded file at " + file + ": " + e);
            }
            try (InputStream input = connection.getInputStream(); FileOutputStream output = fileOutput) {
                byte[] buffer = new byte[8192];
                int len;
                while ((len = input.read(buffer)) != -1) {
                    try {
                        output.write(buffer, 0, len);
                    } catch (IOException e) {
                        throw new DownloadException(0, false, "Unable to write downloaded file at " + file + ": " + e);
                    }
                }
            }
        } finally {
            connection.disconnect();
        }
    }

    private static String readErrorBody(HttpURLConnection connection) {
        InputStream error = connection.getErrorStream();
        if (error == null) {
            return "";
        }
        try (BufferedReader reader = new BufferedReader(new InputStreamReader(error, StandardCharsets.UTF_8))) {
            String body = reader.lines().collect(Collectors.joining("\n"));
            return body.substring(0, Math.min(body.length(), 200));
        } catch (IOException | UncheckedIOException e) {
            return "";
        }
    }
}
