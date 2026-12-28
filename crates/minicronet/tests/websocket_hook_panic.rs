use std::{
    io::{BufRead, BufReader},
    process::{Command, Stdio},
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    },
    time::Duration,
};

use minicronet::{Engine, EngineConfig, Error, WebSocketConfig, WebSocketEvent};

// A scripted peer keeps the TCP connection open after upgrade. Its timeout
// fails the test if the Rust event stream ends without cancelling the Core.
const PEER: &str = r#"
import base64, hashlib, socket, sys
with socket.socket() as listener:
    listener.bind(('127.0.0.1', 0))
    listener.listen(1)
    listener.settimeout(5)
    print('ws://127.0.0.1:%d/' % listener.getsockname()[1], flush=True)
    client, _ = listener.accept()
    with client, client.makefile('rb') as stream:
        client.settimeout(5)
        fields = {}
        for line in stream:
            if line == b'\r\n':
                break
            name, _, value = line.partition(b':')
            fields[name.lower()] = value.strip()
        key = fields[b'sec-websocket-key'] + b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
        accept = base64.b64encode(hashlib.sha1(key).digest())
        client.sendall(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n'
                       b'Connection: Upgrade\r\nSec-WebSocket-Accept: ' + accept + b'\r\n\r\n')
        if sys.argv[1] == 'message':
            client.sendall(b'\x82\x01x')
        if stream.read(1):
            raise RuntimeError('expected the client to disconnect')
"#;

fn check_disconnect(mode: &str, panic_at: usize) {
    let engine = Engine::new(EngineConfig::default()).unwrap();
    let python = if cfg!(windows) { "python" } else { "python3" };
    let mut peer = Command::new(python)
        .args(["-c", PEER, mode])
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let mut url = String::new();
    BufReader::new(peer.stdout.take().unwrap())
        .read_line(&mut url)
        .unwrap();
    let socket = engine
        .websocket(WebSocketConfig::new(url.trim(), "http://127.0.0.1"))
        .unwrap();
    let calls = AtomicUsize::new(0);
    socket.set_event_callback(Arc::new(move || {
        if calls.fetch_add(1, Ordering::Relaxed) == panic_at {
            // Exercise unwinding without printing a panic from a Core thread.
            std::panic::resume_unwind(Box::new("test event hook"));
        }
    }));
    let mut events = socket.start().unwrap();
    let mut next = || {
        events
            .blocking_next_timeout(Duration::from_secs(5))
            .unwrap()
    };
    assert!(matches!(next(), Some(WebSocketEvent::Open { .. })));
    if mode == "message" {
        assert!(matches!(next(), Some(WebSocketEvent::Message { .. })));
    }
    assert!(matches!(next(), Some(WebSocketEvent::Failure(f)) if f.error == Error::CallbackPanic));
    assert!(next().is_none());
    assert!(
        peer.wait().unwrap().success(),
        "Core did not disconnect after {mode} hook panic"
    );
}

#[test]
fn open_hook_panic_cancels_the_transport() {
    check_disconnect("open", 0);
}

#[test]
fn message_hook_panic_cancels_the_transport() {
    check_disconnect("message", 1);
}
