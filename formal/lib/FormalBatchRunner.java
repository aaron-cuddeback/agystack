import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.io.File;
import java.io.IOException;
import java.io.InputStream;
import java.io.PrintStream;
import java.lang.reflect.Method;
import java.net.StandardProtocolFamily;
import java.net.URL;
import java.net.URLClassLoader;
import java.net.UnixDomainSocketAddress;
import java.nio.channels.Channels;
import java.nio.channels.ClosedChannelException;
import java.nio.channels.FileChannel;
import java.nio.channels.FileLock;
import java.nio.channels.OverlappingFileLockException;
import java.nio.channels.ServerSocketChannel;
import java.nio.channels.SocketChannel;
import java.nio.charset.StandardCharsets;
import java.nio.file.AtomicMoveNotSupportedException;
import java.nio.file.Files;
import java.nio.file.LinkOption;
import java.nio.file.Path;
import java.nio.file.StandardCopyOption;
import java.nio.file.StandardOpenOption;
import java.nio.file.attribute.BasicFileAttributes;
import java.nio.file.attribute.PosixFilePermissions;
import java.security.Permission;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.IdentityHashMap;
import java.util.List;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicLong;
import java.util.jar.JarFile;
import java.util.zip.ZipEntry;

public final class FormalBatchRunner {
    private static final int OP_SHUTDOWN = -1;
    private static final int OP_PING = -2;
    private static final int FLAG_RECYCLING = 1;
    private static final int DEFAULT_MAX_REQUESTS = 25;
    private static final long DEFAULT_IDLE_SECONDS = 120L;
    private static final int MAX_STRING_BYTES = 16 * 1024 * 1024;
    private static final Set<String> SINGLE_PATH_FLAGS = Set.of(
        "-config",
        "-metadir",
        "-dump",
        "-userFile"
    );

    private static final class ExitTrappedException extends SecurityException {
        private static final long serialVersionUID = 1L;
        final int status;

        ExitTrappedException(int status) {
            super("System.exit(" + status + ") trapped");
            this.status = status;
        }
    }

    @SuppressWarnings("removal")
    private static final class ExitTrapSecurityManager extends SecurityManager {
        volatile boolean trapExit = false;

        @Override
        public void checkPermission(Permission perm) {
        }

        @Override
        public void checkPermission(Permission perm, Object context) {
        }

        @Override
        public void checkExit(int status) {
            if (trapExit) {
                throw new ExitTrappedException(status);
            }
        }
    }

    @SuppressWarnings("removal")
    private static void installExitTrap(ExitTrapSecurityManager manager) {
        try {
            System.setSecurityManager(manager);
        } catch (UnsupportedOperationException | SecurityException ignored) {
        }
    }

    private static Integer findTrappedExitStatus(Throwable start) {
        IdentityHashMap<Throwable, Boolean> seen = new IdentityHashMap<>();
        Throwable cur = start;
        while (cur != null && !seen.containsKey(cur)) {
            seen.put(cur, Boolean.TRUE);
            if (cur instanceof ExitTrappedException) {
                return ((ExitTrappedException) cur).status;
            }
            cur = cur.getCause();
        }
        return null;
    }

    static boolean hasVirtualMachineError(Throwable start) {
        if (start == null) {
            return false;
        }
        IdentityHashMap<Throwable, Boolean> seen = new IdentityHashMap<>();
        ArrayDeque<Throwable> stack = new ArrayDeque<>();
        stack.push(start);
        while (!stack.isEmpty()) {
            Throwable cur = stack.pop();
            if (cur == null || seen.containsKey(cur)) {
                continue;
            }
            seen.put(cur, Boolean.TRUE);
            if (cur instanceof VirtualMachineError) {
                return true;
            }
            Throwable cause = cur.getCause();
            if (cause != null) {
                stack.push(cause);
            }
            for (Throwable sup : cur.getSuppressed()) {
                if (sup != null) {
                    stack.push(sup);
                }
            }
        }
        return false;
    }

    private static Object readFileKey(Path path) {
        try {
            return Files.readAttributes(path, BasicFileAttributes.class, LinkOption.NOFOLLOW_LINKS).fileKey();
        } catch (IOException ignored) {
            return null;
        }
    }

    private static boolean readyMarkerMatchesPid(Path readyPath, int expectedPid) {
        try {
            if (Files.isSymbolicLink(readyPath) || !Files.isRegularFile(readyPath)) {
                return false;
            }
            String raw = Files.readString(readyPath, StandardCharsets.UTF_8).trim();
            return Long.parseLong(raw) == expectedPid;
        } catch (IOException | NumberFormatException ignored) {
            return false;
        }
    }

    private static String readStr(DataInputStream in) throws IOException {
        int len = in.readInt();
        if (len < 0 || len > MAX_STRING_BYTES) {
            throw new IllegalArgumentException("Bad string length: " + len);
        }
        byte[] buf = new byte[len];
        in.readFully(buf);
        return new String(buf, StandardCharsets.UTF_8);
    }

    private static int parsePositiveInt(String raw, int fallback) {
        if (raw == null || raw.isBlank()) {
            return fallback;
        }
        try {
            int parsed = Integer.parseInt(raw.trim());
            return parsed >= 1 ? parsed : fallback;
        } catch (NumberFormatException ignored) {
            return fallback;
        }
    }

    private static long parseNonNegativeLong(String raw, long fallback) {
        if (raw == null || raw.isBlank()) {
            return fallback;
        }
        try {
            long parsed = Long.parseLong(raw.trim());
            return parsed >= 0L ? parsed : fallback;
        } catch (NumberFormatException ignored) {
            return fallback;
        }
    }

    private static String resolvePath(Path cwdPath, String value) {
        Path p = Path.of(value);
        return p.isAbsolute() ? value : cwdPath.resolve(p).normalize().toString();
    }

    private static List<String> rewriteArgs(String cwd, List<String> rawArgs) {
        List<String> out = new ArrayList<>(rawArgs.size());
        Path cwdPath = Path.of(cwd);
        for (int i = 0; i < rawArgs.size(); i++) {
            String a = rawArgs.get(i);
            if (SINGLE_PATH_FLAGS.contains(a) && i + 1 < rawArgs.size()) {
                out.add(a);
                out.add(resolvePath(cwdPath, rawArgs.get(++i)));
            } else if ("-dumpTrace".equals(a) && i + 2 < rawArgs.size()) {
                out.add(a);
                out.add(rawArgs.get(++i));
                out.add(resolvePath(cwdPath, rawArgs.get(++i)));
            } else if (i == rawArgs.size() - 1 && !a.startsWith("-")) {
                out.add(resolvePath(cwdPath, a));
            } else {
                out.add(a);
            }
        }
        return out;
    }

    private static void configureResolver(URLClassLoader cl, Class<?> tlcCls, Object tlcObj) {
        try {
            Object mainFileObj = tlcCls.getMethod("getMainFile").invoke(tlcObj);
            String mainFile = mainFileObj instanceof String ? (String) mainFileObj : "";
            Class<?> fileUtilCls = Class.forName("util.FileUtil", true, cl);
            Object dirObj = fileUtilCls.getMethod("parseDirname", String.class).invoke(null, mainFile);
            String dir = dirObj instanceof String ? (String) dirObj : "";
            Class<?> ftsCls = Class.forName("util.FilenameToStream", true, cl);
            Class<?> sfsCls = Class.forName("util.SimpleFilenameToStream", true, cl);
            Object resolver = !dir.isEmpty()
                ? sfsCls.getConstructor(String.class).newInstance(dir)
                : sfsCls.getConstructor().newInstance();
            tlcCls.getMethod("setResolver", ftsCls).invoke(tlcObj, resolver);
        } catch (ReflectiveOperationException ignored) {
        }
    }

    private static int mapExitStatus(URLClassLoader cl, int rawCode) {
        try {
            Class<?> exitStatusCls = Class.forName("tlc2.output.EC$ExitStatus", true, cl);
            Method mapper = exitStatusCls.getMethod("errorConstantToExitStatus", int.class);
            return (Integer) mapper.invoke(null, rawCode);
        } catch (ReflectiveOperationException ignored) {
            return rawCode;
        }
    }

    private static void writeReadyMarker(Path readyPath, long pid) throws IOException {
        Path tmp = readyPath.resolveSibling(readyPath.getFileName().toString() + ".tmp." + pid);
        Files.writeString(tmp, pid + "\n", StandardCharsets.UTF_8);
        try {
            Files.move(tmp, readyPath, StandardCopyOption.REPLACE_EXISTING, StandardCopyOption.ATOMIC_MOVE);
        } catch (AtomicMoveNotSupportedException ignored) {
            Files.move(tmp, readyPath, StandardCopyOption.REPLACE_EXISTING);
        }
    }

    private static void writeResponse(
        DataOutputStream out,
        int exitCode,
        int pid,
        int flags,
        byte[] payload
    ) throws IOException {
        out.writeInt(exitCode);
        out.writeInt(pid);
        out.writeInt(flags);
        out.writeInt(payload.length);
        out.write(payload);
        out.flush();
    }

    private static final class JarByteCache implements AutoCloseable {
        private static final byte[] MISSING = new byte[0];
        private final JarFile jar;
        private final URL jarUrl;
        private final ConcurrentHashMap<String, byte[]> entries = new ConcurrentHashMap<>();

        JarByteCache(File jarFile) throws IOException {
            this.jar = new JarFile(jarFile);
            this.jarUrl = jarFile.toURI().toURL();
        }

        URL jarUrl() {
            return jarUrl;
        }

        byte[] readEntry(String entryName) {
            byte[] cached = entries.get(entryName);
            if (cached != null) {
                return cached == MISSING ? null : cached;
            }
            byte[] loaded = MISSING;
            synchronized (jar) {
                ZipEntry entry = jar.getEntry(entryName);
                if (entry != null && !entry.isDirectory()) {
                    try (InputStream in = jar.getInputStream(entry)) {
                        loaded = in.readAllBytes();
                    } catch (IOException ignored) {
                        loaded = MISSING;
                    }
                }
            }
            entries.putIfAbsent(entryName, loaded);
            return loaded == MISSING ? null : loaded;
        }

        @Override
        public void close() {
            try {
                jar.close();
            } catch (IOException ignored) {
            }
        }
    }

    private static final class CachedJarClassLoader extends URLClassLoader {
        private final JarByteCache cache;

        CachedJarClassLoader(JarByteCache cache, ClassLoader parent) {
            super(new URL[]{cache.jarUrl()}, parent);
            this.cache = cache;
        }

        @Override
        protected Class<?> findClass(String name) throws ClassNotFoundException {
            String entryName = name.replace('.', '/') + ".class";
            byte[] bytes = cache.readEntry(entryName);
            if (bytes == null) {
                return super.findClass(name);
            }
            int dot = name.lastIndexOf('.');
            if (dot != -1) {
                String pkg = name.substring(0, dot);
                if (getDefinedPackage(pkg) == null) {
                    try {
                        definePackage(pkg, null, null, null, null, null, null, null);
                    } catch (IllegalArgumentException ignored) {
                    }
                }
            }
            return defineClass(name, bytes, 0, bytes.length);
        }

        @Override
        public InputStream getResourceAsStream(String name) {
            if (name != null) {
                String normalized = name.startsWith("/") ? name.substring(1) : name;
                byte[] bytes = cache.readEntry(normalized);
                if (bytes != null) {
                    return new ByteArrayInputStream(bytes);
                }
            }
            return super.getResourceAsStream(name);
        }
    }

    private static int executeTlc(
        JarByteCache jarCache,
        String cwd,
        String tlaLib,
        String tmpdir,
        List<String> tlcArgs,
        PrintStream origOut,
        PrintStream origErr,
        String origTmpdir,
        String origTlaLib,
        ExitTrapSecurityManager exitTrap,
        AtomicBoolean fatalError,
        ByteArrayOutputStream cap
    ) {
        PrintStream capPs = new PrintStream(cap, true, StandardCharsets.UTF_8);
        ClassLoader origCcl = Thread.currentThread().getContextClassLoader();
        int exitCode = 1;

        System.setOut(capPs);
        System.setErr(capPs);
        if (!tmpdir.isEmpty()) {
            System.setProperty("java.io.tmpdir", tmpdir);
        } else {
            System.setProperty("java.io.tmpdir", origTmpdir);
        }
        if (!tlaLib.isEmpty()) {
            System.setProperty("TLA-Library", tlaLib);
        } else {
            System.clearProperty("TLA-Library");
        }
        exitTrap.trapExit = true;

        try (URLClassLoader cl = new CachedJarClassLoader(jarCache, ClassLoader.getPlatformClassLoader())) {
            Thread.currentThread().setContextClassLoader(cl);

            Class<?> toolIoCls = Class.forName("util.ToolIO", true, cl);
            toolIoCls.getField("out").set(null, capPs);
            toolIoCls.getField("err").set(null, capPs);
            toolIoCls.getMethod("setUserDir", String.class).invoke(null, cwd);

            Class<?> tlcCls = Class.forName("tlc2.TLC", true, cl);
            Object tlcObj = tlcCls.getDeclaredConstructor().newInstance();
            Method handleParams = tlcCls.getMethod("handleParameters", String[].class);
            Method process = tlcCls.getMethod("process");

            List<String> rewritten = rewriteArgs(cwd, tlcArgs);
            boolean okParams = (Boolean) handleParams.invoke(tlcObj, (Object) rewritten.toArray(new String[0]));
            if (okParams) {
                configureResolver(cl, tlcCls, tlcObj);
                int rawCode = (Integer) process.invoke(tlcObj);
                exitCode = mapExitStatus(cl, rawCode);
            } else {
                exitCode = 1;
            }
        } catch (Throwable t) {
            Integer trapped = findTrappedExitStatus(t);
            if (trapped != null) {
                exitCode = trapped;
            } else {
                if (hasVirtualMachineError(t)) {
                    fatalError.set(true);
                }
                t.printStackTrace(capPs);
                exitCode = 1;
            }
        } finally {
            Thread.currentThread().setContextClassLoader(origCcl);
            capPs.flush();
            System.setOut(origOut);
            System.setErr(origErr);
            System.setProperty("java.io.tmpdir", origTmpdir);
            if (origTlaLib != null) {
                System.setProperty("TLA-Library", origTlaLib);
            } else {
                System.clearProperty("TLA-Library");
            }
        }
        return exitCode;
    }

    public static void main(String[] args) throws Exception {
        if (args.length < 2) {
            System.err.println("usage: FormalBatchRunner <socket_path> <tla2tools_jar> [max_requests] [parent_pid] [idle_seconds]");
            System.exit(2);
        }
        String sockStr = args[0];
        String jarStr = args[1];
        int maxRequests = parsePositiveInt(
            args.length >= 3 ? args[2] : System.getenv("AGYSTACK_TLC_WORKER_MAX_REQUESTS"),
            DEFAULT_MAX_REQUESTS
        );
        long parentPid = parseNonNegativeLong(
            args.length >= 4 ? args[3] : System.getenv("AGYSTACK_TLC_WORKER_PARENT_PID"),
            0L
        );
        long idleSeconds = parseNonNegativeLong(
            args.length >= 5 ? args[4] : System.getenv("AGYSTACK_TLC_WORKER_IDLE_SECONDS"),
            DEFAULT_IDLE_SECONDS
        );

        File jarFile = new File(jarStr);
        if (!jarFile.isFile()) {
            System.err.println("Missing tla2tools jar: " + jarStr);
            System.exit(2);
        }
        final String origTmpdir = System.getProperty("java.io.tmpdir");
        if (origTmpdir == null || origTmpdir.isBlank()) {
            System.err.println("Missing java.io.tmpdir system property");
            System.exit(2);
        }
        final JarByteCache jarCache = new JarByteCache(jarFile);

        final ExitTrapSecurityManager exitTrap = new ExitTrapSecurityManager();
        installExitTrap(exitTrap);
        exitTrap.trapExit = true;

        final PrintStream origOut = System.out;
        final PrintStream origErr = System.err;
        final String origTlaLib = System.getProperty("TLA-Library");
        final int selfPid = (int) ProcessHandle.current().pid();

        final Path sockPath = Path.of(sockStr);
        final Path readyPath = Path.of(sockStr + ".ready");
        final Path lockPath = Path.of(sockStr + ".lock");
        Files.deleteIfExists(readyPath);
        Files.deleteIfExists(sockPath);

        final ServerSocketChannel server = ServerSocketChannel.open(StandardProtocolFamily.UNIX);
        server.bind(UnixDomainSocketAddress.of(sockPath));
        try {
            Files.setPosixFilePermissions(sockPath, PosixFilePermissions.fromString("rw-------"));
        } catch (UnsupportedOperationException | IOException ignored) {
        }
        final Object sockFileKey = readFileKey(sockPath);

        final Object cleanupLock = new Object();
        final AtomicBoolean pathsUnlinked = new AtomicBoolean(false);
        final Runnable cleanupSocketFiles = () -> {
            synchronized (cleanupLock) {
                if (pathsUnlinked.compareAndSet(false, true)) {
                    try (FileChannel lockChannel = FileChannel.open(
                        lockPath,
                        StandardOpenOption.CREATE,
                        StandardOpenOption.WRITE
                    )) {
                        FileLock fileLock = null;
                        try {
                            fileLock = lockChannel.tryLock();
                        } catch (OverlappingFileLockException ignored) {
                        }
                        if (fileLock != null) {
                            try {
                                boolean ownsReady = readyMarkerMatchesPid(readyPath, selfPid);
                                boolean readyAbsent = !Files.exists(readyPath, LinkOption.NOFOLLOW_LINKS);
                                Object curSockKey = readFileKey(sockPath);
                                boolean ownsSock = sockFileKey != null
                                    ? sockFileKey.equals(curSockKey)
                                    : ownsReady;
                                if (ownsReady) {
                                    try {
                                        Files.deleteIfExists(readyPath);
                                    } catch (IOException ignored) {
                                    }
                                }
                                if (ownsSock && (ownsReady || readyAbsent)) {
                                    try {
                                        Files.deleteIfExists(sockPath);
                                    } catch (IOException ignored) {
                                    }
                                }
                            } finally {
                                try {
                                    fileLock.release();
                                } catch (IOException ignored) {
                                }
                            }
                        }
                    } catch (IOException ignored) {
                    }
                    try {
                        server.close();
                    } catch (IOException ignored) {
                    }
                }
            }
        };

        Runtime.getRuntime().addShutdownHook(new Thread(cleanupSocketFiles, "tlc-worker-cleanup"));

        final AtomicBoolean busy = new AtomicBoolean(false);
        final AtomicLong lastActivityNanos = new AtomicLong(System.nanoTime());

        if (parentPid > 0L || idleSeconds > 0L) {
            Thread watchdog = new Thread(() -> {
                while (true) {
                    try {
                        Thread.sleep(250L);
                    } catch (InterruptedException ignored) {
                        return;
                    }
                    boolean parentGone = parentPid > 0L
                        && !ProcessHandle.of(parentPid).map(ProcessHandle::isAlive).orElse(false);
                    boolean idleExpired = idleSeconds > 0L
                        && !busy.get()
                        && (System.nanoTime() - lastActivityNanos.get()) >= idleSeconds * 1_000_000_000L;
                    if (parentGone || idleExpired) {
                        cleanupSocketFiles.run();
                        jarCache.close();
                        exitTrap.trapExit = false;
                        Runtime.getRuntime().halt(0);
                    }
                }
            }, "tlc-worker-watchdog");
            watchdog.setDaemon(true);
            watchdog.start();
        }

        writeReadyMarker(readyPath, selfPid);

        int handled = 0;
        while (true) {
            SocketChannel accepted;
            try {
                accepted = server.accept();
            } catch (ClosedChannelException closed) {
                break;
            }
            boolean stopAfterClient = false;
            try (SocketChannel client = accepted) {
                DataInputStream in = new DataInputStream(Channels.newInputStream(client));
                DataOutputStream out = new DataOutputStream(Channels.newOutputStream(client));
                int argc = in.readInt();

                if (argc == OP_SHUTDOWN) {
                    cleanupSocketFiles.run();
                    writeResponse(out, 0, selfPid, FLAG_RECYCLING, new byte[0]);
                    stopAfterClient = true;
                } else if (argc == OP_PING) {
                    lastActivityNanos.set(System.nanoTime());
                    byte[] info = (selfPid + " " + handled + " " + maxRequests + "\n")
                        .getBytes(StandardCharsets.UTF_8);
                    writeResponse(out, 0, selfPid, 0, info);
                } else if (argc < 3 || argc > 1024) {
                    byte[] msg = "bad argc\n".getBytes(StandardCharsets.UTF_8);
                    writeResponse(out, 2, selfPid, 0, msg);
                } else {
                    String cwd = readStr(in);
                    String tlaLib = readStr(in);
                    String tmpdir = readStr(in);
                    List<String> tlcArgs = new ArrayList<>(argc - 3);
                    for (int i = 3; i < argc; i++) {
                        tlcArgs.add(readStr(in));
                    }

                    busy.set(true);
                    AtomicBoolean fatalError = new AtomicBoolean(false);
                    ByteArrayOutputStream cap = new ByteArrayOutputStream(65536);
                    int exitCode;
                    try {
                        exitCode = executeTlc(
                            jarCache,
                            cwd,
                            tlaLib,
                            tmpdir,
                            tlcArgs,
                            origOut,
                            origErr,
                            origTmpdir,
                            origTlaLib,
                            exitTrap,
                            fatalError,
                            cap
                        );
                    } finally {
                        lastActivityNanos.set(System.nanoTime());
                        busy.set(false);
                    }

                    handled++;
                    boolean shouldRecycle = handled >= maxRequests || fatalError.get();
                    if (shouldRecycle) {
                        cleanupSocketFiles.run();
                        stopAfterClient = true;
                    }
                    writeResponse(
                        out,
                        exitCode,
                        selfPid,
                        shouldRecycle ? FLAG_RECYCLING : 0,
                        cap.toByteArray()
                    );
                }
            } catch (IOException | IllegalArgumentException ignored) {
                if (stopAfterClient) {
                    break;
                }
            } catch (Error err) {
                break;
            }
            if (stopAfterClient) {
                break;
            }
        }

        cleanupSocketFiles.run();
        jarCache.close();
        exitTrap.trapExit = false;
        Runtime.getRuntime().halt(0);
    }
}
