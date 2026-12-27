package com.picoforge.linkdesk.companion;

import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicBoolean;
import javax.net.ssl.*;

/** Direct HTTP/1.1 over system-trusted TLS, retaining the original hostname for SNI and verification. */
final class ReleaseHttp {
    private static final int CONNECT_MS = 5000;
    private static final int READ_MS = 8000;
    private static final int HEADER_LIMIT = 32768;
    private static final Map<String, Long> SLOW = new ConcurrentHashMap<>();
    private static final ExecutorService DNS = Executors.newFixedThreadPool(2, task -> {
        Thread thread = new Thread(task, "linkdesk-update-dns");
        thread.setDaemon(true);
        return thread;
    });

    private static InetAddress[] resolve(String host) throws IOException {
        Future<InetAddress[]> search = DNS.submit(() -> InetAddress.getAllByName(host));
        try {
            return search.get(5, TimeUnit.SECONDS);
        } catch (InterruptedException stopped) {
            Thread.currentThread().interrupt();
            throw new IOException(stopped);
        } catch (ExecutionException | TimeoutException failed) {
            throw new IOException(failed);
        } finally {
            search.cancel(true);
        }
    }

    static URL checked(URL url, boolean release) throws IOException {
        String host = url.getHost();
        if (!"https".equals(url.getProtocol()) || url.getUserInfo() != null || url.getPort() != -1
                || url.getRef() != null || !(release ? "github.com".equals(host)
                || "release-assets.githubusercontent.com".equals(host) || "objects.githubusercontent.com".equals(host)
                : "api.github.com".equals(host))) throw new IOException();
        return url;
    }

    static List<InetAddress> ordered(InetAddress[] addresses, String host) {
        long now = System.nanoTime();
        SLOW.entrySet().removeIf(e -> e.getValue() < now);
        List<InetAddress> first = new ArrayList<>(), second = new ArrayList<>(), slow = new ArrayList<>();
        Class<?> preferred = addresses.length == 0 ? Inet4Address.class : addresses[0].getClass();
        for (InetAddress address : addresses) {
            List<InetAddress> target = SLOW.containsKey(host + "/" + address.getHostAddress()) ? slow
                    : address.getClass() == preferred ? first : second;
            if (!target.contains(address)) target.add(address);
        }
        List<InetAddress> all = new ArrayList<>();
        for (int i = 0; i < Math.max(first.size(), second.size()); i++) {
            if (i < first.size()) all.add(first.get(i));
            if (i < second.size()) all.add(second.get(i));
        }
        all.addAll(slow);
        return all.subList(0, Math.min(all.size(), 8));
    }

    static Response open(URL target, boolean release, String range, boolean follow) throws IOException {
        for (int redirects = 0; redirects <= 3; redirects++) {
            boolean apiAsset = redirects == 0 && release && "api.github.com".equals(target.getHost())
                    && target.getPath().matches("/repos/xiemin2161/vr-linkdesk/releases/assets/[1-9][0-9]*")
                    && target.getQuery() == null;
            Response response = race(checked(target, release && !apiAsset), range, apiAsset);
            if (follow && response.redirect()) {
                try (Response ignored = response) {
                    String next = response.header("location");
                    if (next == null) throw new IOException();
                    target = new URL(target, next);
                }
            } else return response;
        }
        throw new IOException();
    }

    private static Response race(URL target, String range, boolean apiAsset) throws IOException {
        String host = target.getHost();
        List<InetAddress> addresses = ordered(resolve(host), host);
        if (addresses.isEmpty()) throw new IOException();
        ExecutorService workers = Executors.newFixedThreadPool(Math.min(2, addresses.size()));
        CompletionService<Response> result = new ExecutorCompletionService<>(workers);
        Set<Socket> sockets = ConcurrentHashMap.newKeySet();
        AtomicBoolean stopped = new AtomicBoolean();
        Response winner = null;
        try {
            for (int i = 0; i < addresses.size(); i++) {
                InetAddress address = addresses.get(i);
                final boolean stagger = i == 1;
                result.submit(() -> {
                    if (stagger) Thread.sleep(250);
                    Socket raw = new Socket(Proxy.NO_PROXY);
                    sockets.add(raw);
                    try {
                        if (stopped.get()) throw new IOException();
                        raw.connect(new InetSocketAddress(address, 443), CONNECT_MS);
                        raw.setSoTimeout(READ_MS);
                        SSLSocket ssl = (SSLSocket) ((SSLSocketFactory) SSLSocketFactory.getDefault())
                                .createSocket(raw, host, 443, true);
                        SSLParameters tls = ssl.getSSLParameters();
                        tls.setEndpointIdentificationAlgorithm("HTTPS");
                        tls.setServerNames(Collections.singletonList(new SNIHostName(host)));
                        ssl.setSSLParameters(tls);
                        ssl.startHandshake();
                        String path = target.getFile().isEmpty() ? "/" : target.getFile();
                        if (path.indexOf('\r') >= 0 || path.indexOf('\n') >= 0) throw new IOException();
                        String request = "GET " + path + " HTTP/1.1\r\nHost: " + host
                                + "\r\nUser-Agent: VR-LinkDesk-PICO\r\nAccept-Encoding: identity\r\nConnection: close\r\n"
                                + (apiAsset ? "Accept: application/octet-stream\r\n" : "")
                                + (range == null ? "" : "Range: " + range + "\r\n") + "\r\n";
                        ssl.getOutputStream().write(request.getBytes(StandardCharsets.US_ASCII));
                        ssl.getOutputStream().flush();
                        Response response = new Response(raw, ssl, target, address);
                        if (stopped.get()) throw new IOException();
                        return response;
                    } catch (Exception error) {
                        close(raw);
                        sockets.remove(raw);
                        if (!stopped.get()) markSlow(host, address);
                        throw error;
                    }
                });
            }
            long until = System.nanoTime() + 15_000_000_000L;
            for (int i = 0; i < addresses.size(); i++) {
                Future<Response> next = result.poll(Math.max(1L, until - System.nanoTime()), TimeUnit.NANOSECONDS);
                if (next == null) throw new IOException();
                try {
                    winner = next.get();
                    return winner;
                } catch (ExecutionException failedRoute) { /* try another system DNS address */ }
            }
            throw new IOException();
        } catch (InterruptedException stoppedRequest) {
            Thread.currentThread().interrupt();
            throw new IOException(stoppedRequest);
        } finally {
            stopped.set(true);
            workers.shutdownNow();
            for (Socket socket : sockets) if (winner == null || socket != winner.raw) close(socket);
        }
    }

    private static void markSlow(String host, InetAddress address) {
        SLOW.put(host + "/" + address.getHostAddress(), System.nanoTime() + 30_000_000_000L);
    }

    private static void close(Socket socket) {
        try { socket.close(); } catch (IOException ignored) { }
    }

    static final class Response implements Closeable {
        private final Socket raw, socket;
        private final String host;
        private final InetAddress address;
        private final Map<String, String> headers = new HashMap<>();
        final URL url;
        final int status;
        final long length;
        final InputStream body;

        Response(Socket raw, SSLSocket socket, URL url, InetAddress address) throws IOException {
            this.raw = raw;
            this.socket = socket;
            this.url = url;
            this.host = url.getHost();
            this.address = address;
            InputStream input = new BufferedInputStream(socket.getInputStream());
            int total = 0, code = 0;
            do {
                headers.clear();
                String first = line(input);
                if (!first.matches("HTTP/1\\.[01] [1-5][0-9]{2}( .*)?")) throw new IOException();
                code = Integer.parseInt(first.substring(9, 12));
                total += first.length() + 2;
                for (String header; !(header = line(input)).isEmpty();) {
                    total += header.length() + 2;
                    if (total > HEADER_LIMIT) throw new IOException();
                    int colon = header.indexOf(':');
                    if (colon <= 0) throw new IOException();
                    String key = header.substring(0, colon).toLowerCase(Locale.ROOT);
                    if (!key.matches("[!#$%&'*+.^_`|~0-9a-z-]+")) throw new IOException();
                    String value = header.substring(colon + 1).trim();
                    if (headers.put(key, value) != null && ("content-length".equals(key)
                            || "transfer-encoding".equals(key) || "content-range".equals(key)
                            || "location".equals(key) || "content-encoding".equals(key))) throw new IOException();
                }
                if (total > HEADER_LIMIT || code == 101) throw new IOException();
            } while (code < 200);
            status = code;
            String encoding = header("content-encoding"), transfer = header("transfer-encoding");
            if (encoding != null && !"identity".equalsIgnoreCase(encoding)) throw new IOException();
            String contentLength = header("content-length");
            if (contentLength != null && !contentLength.matches("[0-9]{1,18}")) throw new IOException();
            length = contentLength == null ? -1 : Long.parseLong(contentLength);
            if (transfer != null) {
                if (!"chunked".equalsIgnoreCase(transfer) || length >= 0) throw new IOException();
                body = new Body(input, -1, true);
            } else body = new Body(input, length, false);
        }

        String header(String key) { return headers.get(key); }
        boolean redirect() { return status == 301 || status == 302 || status == 303 || status == 307 || status == 308; }
        void slow() { markSlow(host, address); }
        @Override public void close() { ReleaseHttp.close(socket); }
    }

    private static String line(InputStream input) throws IOException {
        ByteArrayOutputStream bytes = new ByteArrayOutputStream();
        while (bytes.size() <= HEADER_LIMIT) {
            int b = input.read();
            if (b < 0 || b == '\n') throw new IOException();
            if (b == '\r') {
                if (input.read() != '\n') throw new IOException();
                return bytes.toString(StandardCharsets.ISO_8859_1.name());
            }
            bytes.write(b);
        }
        throw new IOException();
    }

    static final class Body extends InputStream {
        private final InputStream input;
        private final boolean chunked;
        private long remaining;
        private boolean needCrlf, done;

        Body(InputStream input, long size, boolean chunked) {
            this.input = input;
            this.remaining = chunked ? 0 : size;
            this.chunked = chunked;
        }

        @Override public int read() throws IOException {
            byte[] one = new byte[1];
            return read(one, 0, 1) == -1 ? -1 : one[0] & 255;
        }

        @Override public int read(byte[] buffer, int offset, int count) throws IOException {
            if (count == 0) return 0;
            if (done) return -1;
            if (chunked && remaining == 0) {
                if (needCrlf && (input.read() != '\r' || input.read() != '\n')) throw new IOException();
                String size = line(input).split(";", 2)[0];
                if (!size.matches("[a-fA-F0-9]{1,15}")) throw new IOException();
                remaining = Long.parseLong(size, 16);
                if (remaining == 0) {
                    int length = 0;
                    for (String trailer; !(trailer = line(input)).isEmpty();) {
                        length += trailer.length() + 2;
                        if (length > HEADER_LIMIT) throw new IOException();
                    }
                    done = true;
                    return -1;
                }
                needCrlf = true;
            }
            if (remaining == 0) return -1;
            int actual = input.read(buffer, offset, remaining < 0 ? count : (int) Math.min(count, remaining));
            if (actual < 0 && remaining > 0) throw new EOFException();
            if (actual > 0 && remaining > 0) remaining -= actual;
            return actual;
        }
    }
}
