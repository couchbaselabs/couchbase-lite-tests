//! Sends log output (ours and LiteCore's, both via `tracing`) to a LogSlurp server, when a
//! `/newSession` request asks for it. See `environment/LogSlurp`.

use crate::session::lock;
use std::io::Write;
use std::net::TcpStream;
use std::sync::Mutex;
use tracing::{info, warn};
use tracing_subscriber::fmt::MakeWriter;
use tungstenite::client::IntoClientRequest;
use tungstenite::stream::MaybeTlsStream;
use tungstenite::{Message, WebSocket};


static Socket: Mutex<Option<WebSocket<MaybeTlsStream<TcpStream>>>> = Mutex::new(None);


/// Opens a WebSocket to the LogSlurp server at `host_port`; log messages will be sent to it.
/// On failure, logs a warning and carries on without it.
pub fn connect(host_port: &str, log_id: &str, tag: &str) {
    disconnect();
    let url = format!("ws://{host_port}/openLogStream");
    let result = (|| {
        let mut request = url.as_str().into_client_request()?;
        let headers = request.headers_mut();
        headers.insert("CBL-Log-ID", log_id.parse()?);
        headers.insert("CBL-Log-Tag", tag.parse()?);
        let (socket, _) = tungstenite::connect(request)?;
        Ok::<_, Box<dyn std::error::Error>>(socket)
    })();
    match result {
        Ok(socket) => {
            *lock(&Socket) = Some(socket);
            info!("Logging to LogSlurp at {url} with log ID '{log_id}' and tag '{tag}'");
        }
        Err(e) => warn!("Couldn't connect to LogSlurp at {url}: {e}"),
    }
}

/// Stops sending log messages to LogSlurp.
pub fn disconnect() {
    if let Some(mut socket) = lock(&Socket).take() {
        _ = socket.close(None);
        _ = socket.flush();
    }
}


/// A `tracing_subscriber` writer that sends each formatted event to LogSlurp, if connected.
pub struct RemoteWriter;

impl<'a> MakeWriter<'a> for RemoteWriter {
    type Writer = EventBuffer;
    fn make_writer(&'a self) -> EventBuffer { EventBuffer(Vec::new()) }
}

/// Accumulates one formatted event, and sends it when dropped.
pub struct EventBuffer(Vec<u8>);

impl Write for EventBuffer {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        self.0.extend_from_slice(buf);
        return Ok(buf.len())
    }
    fn flush(&mut self) -> std::io::Result<()> { Ok(()) }
}

impl Drop for EventBuffer {
    fn drop(&mut self) {
        if self.0.is_empty() {
            return
        }
        // `try_lock`, since the WebSocket code may itself log while we hold the lock.
        if let Ok(mut socket) = Socket.try_lock() && let Some(ws) = socket.as_mut() {
            let text = String::from_utf8_lossy(&self.0).trim_end().to_string();
            if ws.send(Message::text(text)).is_err() {
                *socket = None;
            }
        }
    }
}
