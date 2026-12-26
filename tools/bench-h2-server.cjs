// Loopback fixture for bench-io-pairs.py. Use Node's built-in HTTP/2 server
// so the client and the fixture have independent protocol implementations.
const http2 = require('node:http2');
const fs = require('node:fs');
const server = http2.createSecureServer({
  key: fs.readFileSync(process.argv[2]),
  cert: fs.readFileSync(process.argv[3]),
  settings: {maxConcurrentStreams: 256}
});
const payload = Buffer.alloc(1024, 'x');
let connections = 0;
server.on('session', session => {
  session.connectionId = ++connections;
});
server.on('stream', (stream, headers, flags, rawHeaders) => {
  const path = headers[':path'];
  if (path === '/headers') {
    const session = stream.session;
    stream.respond({':status': 200, 'content-type': 'application/json'});
    stream.end(JSON.stringify({
      rawHeaders, settings: session.remoteSettings,
      alpn: session.alpnProtocol, connection: session.connectionId
    }));
    return;
  }
  const index = new URL(path, 'https://127.0.0.1').searchParams.get('n');
  stream.respond({':status': 200, 'x-bench-index': index ?? 'warmup',
                  'content-type': 'application/octet-stream',
                  'content-length': payload.length});
  stream.end(payload);
});
server.listen(0, '127.0.0.1', () => console.log(server.address().port));
