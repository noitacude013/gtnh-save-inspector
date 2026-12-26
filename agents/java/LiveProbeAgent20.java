import java.io.File;
import java.io.FileOutputStream;
import java.io.PrintStream;
import java.lang.instrument.Instrumentation;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.lang.reflect.Modifier;
import java.math.BigInteger;
import java.math.BigDecimal;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.util.ArrayList;
import java.util.Base64;
import java.util.Collection;
import java.util.Date;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;

/**
 * Live probe agent for gtnh-save-inspector (protocol version 21).
 *
 * Attached to a running GTNH client/server JVM, it periodically writes one JSON line
 * describing every GregTech meta tile entity it can find:
 *
 * {"time":..., "tick":..., "machines":[{"class":"MTEEyeOfHarmony",
 *  "fullClass":"tectech.thing.metaTileEntity.multi.MTEEyeOfHarmony","mID":15410,
 *  "dim":180,"x":..,"y":..,"z":..,"chunk":[cx,cz],"chunkModified":true,
 *  "fields":{...},"inventory":{...}}]}
 *
 * Version 21 separates evidence-only IDs from the row budget and preserves extension numbers.
 * Version 20 emits reflected BigInteger values as integers, preserving the
 * distinction from decimal strings in extension fields.
 * Version 19 distinguishes unreadable item counts from zero and reports each
 * new server outage, including those shortly after a successful reconnection.
 * Version 18 isolates tile reflection failures and enforces the sampling window
 * in the agent even when the attach helper takes time to return.
 * Version 17 marks position conflicts even across filters and machine caps.
 * Version 16 reports incomplete dimensions, verifies cached chunk coordinates
 * and accumulates inventory totals in a long.
 *
 * Version 15 changes against 14:
 *   - every attach owns a {@link Session}; a new attach invalidates the previous
 *     thread instead of overwriting shared static state, so reconnecting or
 *     running a one-shot inspect while a watch is active can no longer make the
 *     old sampler append stale samples to the new output file (or close it)
 *   - "mbonly=true" skips pipes/hatches *before* the per-sample machine budget is
 *     consumed, because a base full of cables otherwise starves the multiblocks
 *   - fluid stacks report {@code getName()} (the FluidName Forge writes to NBT)
 *     instead of {@code getUnlocalizedName()}, so live and offline values match
 *   - gated one-level expansion of small state holders (*Data/*Handler/...), so
 *     multiblocks that keep their state in a delegate object are readable live
 *
 * Configuration args are a semicolon-separated list:
 * out=PATH;stop=PATH;session=ID;interval=1000;filter=A,B;samples=1;timeoutNanos=0;log=PATH;maxfields=400
 * mbonly=true;delegates=false;mode=machines|worlds|chunk|te;max=500
 */
public class LiveProbeAgent20 {

    /** Parse the filter once per attach, even for multi-ID pipe families. */
    static final class MachineFilter {
        final Set<Integer> ids = new HashSet<Integer>();
        final Set<String> classes = new HashSet<String>();
        final List<String> names = new ArrayList<String>();

        MachineFilter(String spec) {
            for (String token : spec.split(",")) {
                String value = token.trim();
                if (value.isEmpty()) continue;
                if (value.startsWith("=")) {
                    classes.add(value.substring(1));
                } else if (value.startsWith("#")) {
                    try {
                        ids.add(Integer.valueOf(value.substring(1)));
                    } catch (NumberFormatException ignored) {
                        // Invalid IDs never match.
                    }
                } else {
                    names.add(value);
                }
            }
        }

        boolean matches(Object tile, Object mte) {
            String fullName = mte.getClass().getName();
            if (classes.contains(fullName)) return true;
            if (!ids.isEmpty() && ids.contains(metaTileId(tile, mte))) return true;
            for (String name : names) {
                String simple = mte.getClass().getSimpleName();
                if (simple.startsWith(name) || simple.endsWith(name)
                    || fullName.equals(name) || fullName.endsWith("." + name)) return true;
            }
            return false;
        }
    }

    /** Everything one attach owns. A new attach replaces {@link #current}. */
    static final class Session {
        final long generation;
        final PrintStream out;
        final PrintStream log;
        final String stopPath;
        final String sessionTag;
        MachineFilter evidence;
        MachineFilter registeredMultiblocks;
        final Map<String, Set<Integer>> skipPairs = new HashMap<String, Set<Integer>>();
        final MachineFilter filter;   // null = all
        final String mode;        // machines | worlds | chunk | te
        final int maxMachines;
        final int maxFields;
        final Set<Integer> dimFilter;
        final int targetX;
        final int targetY;
        final int targetZ;
        final long intervalMs;
        final int samplesLeft;
        final boolean multiblocksOnly;
        final boolean expandDelegates;
        volatile boolean closed = false;
        int samples = 0;
        long lastStatus = 0L;
        long timeoutNanos;
        long startedNanos;
        boolean timedOut;

        boolean expired() {
            if (timeoutNanos > 0 && System.nanoTime() - startedNanos >= timeoutNanos) {
                timedOut = true;
            }
            return timedOut;
        }

        Session(long generation, PrintStream out, PrintStream log, String stopPath, String sessionTag,
                String filter, String mode, int maxMachines, int maxFields,
                Set<Integer> dimFilter, int targetX, int targetY, int targetZ,
                long intervalMs, int samplesLeft, boolean multiblocksOnly,
                boolean expandDelegates) {
            this.generation = generation;
            this.out = out;
            this.log = log;
            this.stopPath = stopPath;
            this.sessionTag = sessionTag;
            this.filter = filter == null ? null : new MachineFilter(filter);
            this.mode = mode;
            this.maxMachines = maxMachines;
            this.maxFields = maxFields;
            this.dimFilter = dimFilter;
            this.targetX = targetX;
            this.targetY = targetY;
            this.targetZ = targetZ;
            this.intervalMs = intervalMs;
            this.samplesLeft = samplesLeft;
            this.multiblocksOnly = multiblocksOnly;
            this.expandDelegates = expandDelegates;
        }
    }

    /** Bounded expansion of a machine's state-holder objects. */
    static final int MAX_DELEGATE_OBJECTS = 4;
    static final int MAX_DELEGATE_FIELDS = 48;

    static final String MULTIBLOCK_BASE =
        "gregtech.api.metatileentity.implementations.MTEMultiBlockBase";

    static volatile Session current;
    static long generationCounter = 0L;
    static volatile boolean running = true;
    static Instrumentation inst;
    static volatile Class<?> mcClass;

    static void logline(Session session, String message) {
        try {
            if (session != null && session.log != null && !session.closed) {
                session.log.println(new Date() + " " + message);
            }
        } catch (Throwable ignored) {
        }
    }

    static String decodePath(String encoded) {
        return new String(Base64.getDecoder().decode(encoded), StandardCharsets.UTF_8);
    }

    public static void agentmain(String args, Instrumentation instrumentation) {
        // Windows Attach may truncate a long option string without reporting
        // failure. Read an indirect request before returning to the caller.
        if (args != null && args.startsWith("file64=")) {
            try {
                String file = decodePath(args.substring("file64=".length()));
                args = new String(Files.readAllBytes(Paths.get(file)), StandardCharsets.UTF_8);
            } catch (Exception e) {
                throw new IllegalArgumentException("cannot read probe options", e);
            }
        }
        inst = instrumentation;
        String outPath = null;
        String logPath = null;
        String stopPath = null;
        String sessionTag = null;
        String evidence = null, registeredMultiblocks = null, skipPairs = null;
        String filter = null;
        String mode = "machines";
        int maxMachines = 500;
        int maxFields = 400;
        int samplesLeft = 1 << 30;
        long intervalMs = 1000L;
        long timeoutNanos = 0L;
        Set<Integer> dimFilter = null;
        int targetX = 0;
        int targetY = 0;
        int targetZ = 0;
        String targetPos = null;
        boolean multiblocksOnly = false;
        boolean expandDelegates = true;
        try {
            if (args != null) {
                for (String part : args.split(";")) {
                    int eq = part.indexOf('=');
                    if (eq <= 0) {
                        continue;
                    }
                    String key = part.substring(0, eq).trim();
                    String value = part.substring(eq + 1).trim();
                    if (key.equals("out")) {
                        outPath = value;
                    } else if (key.equals("out64")) {
                        outPath = decodePath(value);
                    } else if (key.equals("stop")) {
                        stopPath = value;
                    } else if (key.equals("stop64")) {
                        stopPath = decodePath(value);
                    } else if (key.equals("session")) {
                        sessionTag = value;
                    } else if (key.equals("evidence")) {
                        evidence = value;
                    } else if (key.equals("skipPairs")) {
                        skipPairs = value;
                    } else if (key.equals("mbids")) {
                        registeredMultiblocks = value;
                    } else if (key.equals("filter")) {
                        filter = value.isEmpty() ? null : value;
                    } else if (key.equals("interval")) {
                        intervalMs = Math.max(100L, Long.parseLong(value));
                    } else if (key.equals("samples")) {
                        samplesLeft = Math.max(1, Integer.parseInt(value));
                    } else if (key.equals("timeoutNanos")) {
                        timeoutNanos = Math.max(0L, Long.parseLong(value));
                    } else if (key.equals("log")) {
                        logPath = value;
                    } else if (key.equals("mode")) {
                        mode = value;
                    } else if (key.equals("max")) {
                        maxMachines = Math.max(1, Integer.parseInt(value));
                    } else if (key.equals("maxfields")) {
                        maxFields = Math.max(32, Integer.parseInt(value));
                    } else if (key.equals("mbonly")) {
                        multiblocksOnly = parseBool(value, false);
                    } else if (key.equals("delegates")) {
                        expandDelegates = parseBool(value, true);
                    } else if (key.equals("dim")) {
                        dimFilter = parseDims(value);
                    } else if (key.equals("x")) {
                        targetX = Integer.parseInt(value);
                    } else if (key.equals("y")) {
                        targetY = Integer.parseInt(value);
                    } else if (key.equals("z")) {
                        targetZ = Integer.parseInt(value);
                    } else if (key.equals("pos")) {
                        targetPos = value;
                    }
                }
            }
        } catch (IllegalArgumentException e) {
            throw new IllegalArgumentException("invalid probe options", e);
        }
        if (targetPos != null) {
            String[] parts = targetPos.split(",");
            if (parts.length == 3) {
                try {
                    targetX = Integer.parseInt(parts[0].trim());
                    targetY = Integer.parseInt(parts[1].trim());
                    targetZ = Integer.parseInt(parts[2].trim());
                } catch (Throwable ignored) {
                }
            }
        }
        if (outPath == null) {
            throw new IllegalArgumentException("missing probe output path");
        }
        // Even an automatically named log can be passed to a second CLI via
        // --out. Both readers must be able to distinguish their own records.
        if (sessionTag == null && stopPath != null) {
            String flag = new File(stopPath).getName();
            if (flag.contains(".stop.")) sessionTag = flag;
        }
        PrintStream out = null;
        PrintStream log;
        try {
            File outFile = new File(outPath);
            File parent = outFile.getParentFile();
            if (parent != null) {
                parent.mkdirs();
            }
            out = new PrintStream(new FileOutputStream(outFile, true), true, "UTF-8");
            if (logPath == null) {
                logPath = outPath + ".log";
            }
            log = new PrintStream(new FileOutputStream(logPath, true), true, "UTF-8");
        } catch (Exception e) {
            if (out != null) out.close();
            throw new IllegalStateException("cannot open probe output", e);
        }
        // Changing current invalidates the previous sampler. Only its own
        // thread may close the streams, after notifying its reader of exit.
        Session session;
        synchronized (LiveProbeAgent20.class) {
            generationCounter++;
            session = new Session(generationCounter, out, log, stopPath, sessionTag, filter, mode,
                    maxMachines, maxFields, dimFilter, targetX, targetY, targetZ,
                    intervalMs, samplesLeft, multiblocksOnly, expandDelegates);
            if (evidence != null && session.filter != null) {
                session.evidence = new MachineFilter(evidence);
                session.filter.ids.removeAll(session.evidence.ids);
            }
            if (registeredMultiblocks != null) {
                session.registeredMultiblocks = new MachineFilter(registeredMultiblocks);
            }
            if (skipPairs != null) {
                for (String pair : skipPairs.split(",")) {
                    String[] parts = pair.split(":", 2);
                    if (parts.length == 2) {
                        session.skipPairs.computeIfAbsent(parts[1], key -> new HashSet<Integer>())
                                .add(Integer.valueOf(parts[0]));
                    }
                }
            }
            session.timeoutNanos = timeoutNanos;
            current = session;
        }
        logline(session, "live probe 20 attached (protocol=21, generation=" + session.generation
                + ", interval=" + intervalMs + "ms, filter=" + filter
                + ", mbonly=" + multiblocksOnly + ")");
        retirePreviousAgent(session);
        Thread thread = new Thread(new Runnable() {
            @Override
            public void run() {
                boolean completed = false;
                try {
                    // The attach helper can return long after sampling began.
                    // Bound the actual producer even before Python can poll.
                    session.startedNanos = System.nanoTime();
                    completed = loop(session);
                } finally {
                    // A CLI attach can supersede a GUI watch (or vice versa)
                    // before its client has requested a stop. Leave a durable
                    // terminal record for that client as well.
                    writeLine(session, "{\"status\":\"" + (completed ? "done" : "stopped")
                            + "\"" + (session.timedOut ? ",\"timedOut\":true" : "")
                            + ",\"time\":" + System.currentTimeMillis() + "}");
                    closeQuietly(session);
                    synchronized (LiveProbeAgent20.class) {
                        if (current == session) current = null;
                    }
                    if (session.stopPath != null && session.stopPath.contains(".stop.")) {
                        new File(session.stopPath).delete();
                    }
                }
            }
        }, "gtnh-save-inspector-probe");
        thread.setDaemon(true);
        thread.start();
    }

    static boolean parseBool(String value, boolean fallback) {
        if (value == null) {
            return fallback;
        }
        String lowered = value.trim().toLowerCase();
        if (lowered.equals("true") || lowered.equals("1") || lowered.equals("yes")) {
            return true;
        }
        if (lowered.equals("false") || lowered.equals("0") || lowered.equals("no")) {
            return false;
        }
        return fallback;
    }

    // A new class name avoids the JVM reusing old bytecode on a hot attach.
    // Invalidate older sessions just as a reattach would. Each thread writes the
    // terminal record and closes its streams on the next stale() check.
    static void retirePreviousAgent(Session session) {
        if (inst == null) return;
        for (Class<?> prior : inst.getAllLoadedClasses()) {
            String name = prior.getName();
            if (!"LiveProbeAgent14".equals(name) && !"LiveProbeAgent15".equals(name)
                    && !"LiveProbeAgent16".equals(name) && !"LiveProbeAgent17".equals(name)
                    && !"LiveProbeAgent18".equals(name) && !"LiveProbeAgent19".equals(name)) continue;
            if (prior.getClassLoader() != LiveProbeAgent20.class.getClassLoader()) continue;
            try {
                Field currentField = prior.getDeclaredField("current");
                if (!(name + "$Session").equals(currentField.getType().getName())) continue;
                synchronized (prior) {
                    currentField.setAccessible(true);
                    currentField.set(null, null);
                }
            } catch (ReflectiveOperationException | RuntimeException error) {
                logline(session, "could not retire previous probe: " + error);
            }
        }
    }

    static boolean stale(Session session) {
        return session.closed || current != session || !running;
    }

    // ------------------------------------------------------------------ //
    // reflection helpers
    // ------------------------------------------------------------------ //
    static List<Class<?>> loadedClasses(String name) {
        List<Class<?>> found = new ArrayList<Class<?>>();
        if (inst == null) {
            return found;
        }
        for (Class<?> candidate : inst.getAllLoadedClasses()) {
            if (name.equals(candidate.getName())) {
                found.add(candidate);
            }
        }
        return found;
    }

    static Class<?> loadedClass(String name) {
        List<Class<?>> found = loadedClasses(name);
        return found.isEmpty() ? null : found.get(0);
    }

    static Object findServer() {
        // GTNH 2.9.0 ships a custom system class loader; the same class name can
        // exist more than once. Try every loaded copy instead of only the first.
        List<Class<?>> candidates = loadedClasses("net.minecraft.server.MinecraftServer");
        if (mcClass != null && !candidates.contains(mcClass)) {
            candidates.add(mcClass);
        }
        for (Class<?> candidate : candidates) {
            Object server = findServerIn(candidate);
            if (server != null) {
                mcClass = candidate;
                return server;
            }
        }
        return null;
    }

    static Object findServerIn(Class<?> mcClass) {
        for (Method method : mcClass.getMethods()) {
            if (Modifier.isStatic(method.getModifiers())
                && method.getParameterCount() == 0
                && mcClass.isAssignableFrom(method.getReturnType())) {
                try {
                    method.setAccessible(true);
                    Object value = method.invoke(null);
                    if (value != null) {
                        return value;
                    }
                } catch (Throwable ignored) {
                }
            }
        }
        for (Field field : mcClass.getDeclaredFields()) {
            if (Modifier.isStatic(field.getModifiers()) && mcClass.isAssignableFrom(field.getType())) {
                try {
                    field.setAccessible(true);
                    Object value = field.get(null);
                    if (value != null) {
                        return value;
                    }
                } catch (Throwable ignored) {
                }
            }
        }
        return null;
    }

    static List<Object> worlds(Object server) {
        List<Object> result = new ArrayList<Object>();
        collectNamed(server, "worldServers", result);
        collectNamed(server, "field_71305_c", result);
        if (result.isEmpty()) {
            Class<?> type = server.getClass();
            while (type != null && result.isEmpty()) {
                for (Field field : type.getDeclaredFields()) {
                    if (!field.getType().isArray()) {
                        continue;
                    }
                    if (!field.getType().getComponentType().getName().endsWith("WorldServer")) {
                        continue;
                    }
                    try {
                        field.setAccessible(true);
                        Object array = field.get(server);
                        if (array != null) {
                            for (Object item : (Object[]) array) {
                                if (item != null) {
                                    result.add(item);
                                }
                            }
                        }
                    } catch (Throwable ignored) {
                    }
                }
                type = type.getSuperclass();
            }
        }
        return new ArrayList<Object>(result);
    }

    static void collectNamed(Object target, String fieldName, List<Object> result) {
        Class<?> type = target.getClass();
        while (type != null) {
            try {
                Field field = type.getDeclaredField(fieldName);
                field.setAccessible(true);
                Object value = field.get(target);
                if (value instanceof Collection) {
                    for (Object item : (Collection<?>) value) {
                        if (item != null) {
                            result.add(item);
                        }
                    }
                } else if (value != null && value.getClass().isArray()) {
                    for (Object item : (Object[]) value) {
                        if (item != null) {
                            result.add(item);
                        }
                    }
                }
                return;
            } catch (NoSuchFieldException ignored) {
                type = type.getSuperclass();
            } catch (java.util.ConcurrentModificationException error) {
                throw new RuntimeException(error);
            } catch (Throwable ignored) {
                return;
            }
        }
    }

    static List<Object> tileEntities(Object world) {
        Object source = fieldValue(world, "loadedTileEntityList", "field_147482_g");
        List<Object> result = new ArrayList<Object>();
        if (source instanceof Collection) {
            for (Object item : (Collection<?>) source) {
                if (item != null) result.add(item);
            }
        } else if (source instanceof Object[]) {
            for (Object item : (Object[]) source) {
                if (item != null) result.add(item);
            }
        } else {
            throw new IllegalStateException("loaded tile entity list unavailable");
        }
        return result;
    }

    /**
     * Snapshot of the loaded tile entities, retried when the server thread mutates the
     * backing list while we copy it. Iterating the live collection directly throws
     * ConcurrentModificationException and used to drop an entire world's sample.
     */
    static List<Object> tileEntitiesSafe(Session session, Object world) {
        for (int attempt = 0; attempt < 3; attempt++) {
            try {
                return tileEntities(world);
            } catch (Throwable error) {
                if (attempt == 2) {
                    logline(session, "tile entity snapshot failed: " + error);
                }
                try {
                    Thread.sleep(5L);
                } catch (InterruptedException ignored) {
                }
            }
        }
        return null;
    }

    static Object mteOf(Object tileEntity) {
        Class<?> type = tileEntity.getClass();
        while (type != null) {
            for (Field field : type.getDeclaredFields()) {
                String fieldName = field.getName().toLowerCase();
                String fieldType = field.getType().getName();
                if (fieldName.contains("metatileentity") || fieldType.contains("MetaTileEntity")) {
                    try {
                        field.setAccessible(true);
                        Object value = field.get(tileEntity);
                        if (value != null) {
                            return value;
                        }
                    } catch (Throwable ignored) {
                    }
                }
            }
            type = type.getSuperclass();
        }
        return null;
    }

    static Object fieldValue(Object target, String... names) {
        for (String name : names) {
            Class<?> type = target.getClass();
            while (type != null) {
                try {
                    Field field = type.getDeclaredField(name);
                    field.setAccessible(true);
                    return field.get(target);
                } catch (NoSuchFieldException ignored) {
                    type = type.getSuperclass();
                } catch (Throwable ignored) {
                    return null;
                }
            }
        }
        return null;
    }

    static Object methodValue(Object target, String... names) {
        for (String name : names) {
            Class<?> type = target.getClass();
            while (type != null) {
                try {
                    Method method = type.getDeclaredMethod(name);
                    method.setAccessible(true);
                    return method.invoke(target);
                } catch (NoSuchMethodException ignored) {
                    type = type.getSuperclass();
                } catch (Throwable ignored) {
                    return null;
                }
            }
        }
        return null;
    }

    static int dimensionOf(Object world) {
        Object provider = fieldValue(world, "provider", "field_73011_w");
        if (provider == null) {
            return Integer.MIN_VALUE;
        }
        Object id = methodValue(provider, "getDimensionId", "func_76565_k");
        if (id instanceof Integer) {
            return (Integer) id;
        }
        Object field = fieldValue(provider, "dimensionId", "field_76574_g");
        return field instanceof Integer ? (Integer) field : Integer.MIN_VALUE;
    }

    static int tickOf(Object server) {
        Object value = methodValue(server, "getTickCounter", "func_71259_af", "getTickCount");
        if (value instanceof Integer) {
            return (Integer) value;
        }
        if (value instanceof Long) {
            return (int) Math.min(Integer.MAX_VALUE, (Long) value);
        }
        return -1;
    }

    /**
     * Whether a meta tile entity is a multiblock controller.
     *
     * The probe's {@code max=} budget counts every sampled tile entity, so a base
     * with thousands of cables and hatches used to exhaust it before a single
     * controller was reached. Filtering here keeps the budget for the machines
     * the caller asked for.
     */
    static boolean isMultiblockClass(Object mte) {
        if (mte == null) {
            return false;
        }
        for (Class<?> type = mte.getClass(); type != null && type != Object.class;
             type = type.getSuperclass()) {
            if (MULTIBLOCK_BASE.equals(type.getName())) {
                return true;
            }
            String simple = type.getSimpleName();
            if (simple.contains("MultiBlock") || simple.contains("Multiblock")
                || simple.contains("MultiMachine")) {
                return true;
            }
        }
        return false;
    }

    // ------------------------------------------------------------------ //
    // sampling
    // ------------------------------------------------------------------ //
    static boolean stopRequested(Session session) {
        String path = session.stopPath;
        if (path == null) return false;
        if (new File(path).exists()) return true;
        int suffix = path.lastIndexOf(".stop.");
        return suffix >= 0 && new File(path.substring(0, suffix + 5)).exists();
    }

    static boolean loop(Session session) {
        while (!stale(session) && !session.expired()) {
            try {
                if (stopRequested(session)) {
                    logline(session, "stop requested");
                    return false;
                }
                Object server = findServer();
                if (stale(session) || session.expired()) return false;
                if (server == null) {
                    long now = System.currentTimeMillis();
                    if (now - session.lastStatus > 5000L) {
                        session.lastStatus = now;
                        writeLine(session, "{\"status\":\"no-server\",\"time\":" + now + "}");
                    }
                } else if ("chunk".equals(session.mode) || "te".equals(session.mode)) {
                    String inspect;
                    try {
                        inspect = inspectLine(session, server);
                    } catch (Throwable error) {
                        inspect = errorJson("inspect failed: " + error);
                    }
                    if (stale(session)) return false;
                    writeLine(session, inspect);
                    return true;
                } else if ("worlds".equals(session.mode)) {
                    String summary = worldSummaries(session, server);
                    if (summary == null || stale(session)) return false;
                    writeLine(session, summary);
                    return true;
                } else {
                    String line = sample(session, server);
                    if (line != null) {
                        if (stale(session) || stopRequested(session) || session.expired()) return false;
                        writeLine(session, line);
                        // Rate-limit repeated notices only within the same outage.
                        session.lastStatus = 0L;
                        session.samples++;
                        if (session.samples >= session.samplesLeft) {
                            return true;
                        }
                    }
                }
            } catch (Throwable t) {
                logline(session, "ERR " + t);
                // A failed lookup or frame is a gap even if later polls succeed.
                if (!stale(session) && "machines".equals(session.mode)) {
                    writeLine(session, "{\"status\":\"incomplete_sample\"}");
                }
            }
            try {
                long remaining = session.intervalMs;
                while (remaining > 0 && !stale(session) && !session.expired() && !stopRequested(session)) {
                    long wait = Math.min(100L, remaining);
                    if (session.timeoutNanos > 0) {
                        long left = session.timeoutNanos - (System.nanoTime() - session.startedNanos);
                        wait = Math.min(wait, Math.max(1L, left / 1000000L));
                    }
                    Thread.sleep(wait);
                    remaining -= wait;
                }
            } catch (InterruptedException e) {
                return false;
            }
        }
        return false;
    }

    static String sample(Session session, Object server) {
        int tick = tickOf(server);
        Map<BlockPosition, BlockPosition> seen = new HashMap<>();
        List<BlockPosition> emitted = new ArrayList<>();
        List<String> rows = new ArrayList<>();
        Set<Integer> failedDims = new TreeSet<Integer>();
        // Mark a world present before reading entities. An empty list, a
        // read failure and an exhausted machine budget all differ from
        // a dimension that the server never loaded.
        boolean classIdExcluded = false;
        // A class can be used with an ID that is not in the profile.
        // Retain only distinct names, never the excluded machine fields.
        Set<String> excludedClasses = new TreeSet<String>();
        Set<Integer> missingDims = new TreeSet<Integer>();
        if (session.dimFilter != null) missingDims.addAll(session.dimFilter);
        long lastStopCheck = System.nanoTime();
        for (Object world : worlds(server)) {
            if (stale(session)) {
                return null;
            }
            int dimension = dimensionOf(world);
            if (session.dimFilter != null && !session.dimFilter.contains(dimension)) {
                continue;
            }
            missingDims.remove(dimension);
            List<Object> entities = tileEntitiesSafe(session, world);
            if (entities == null) {
                failedDims.add(dimension);
                continue;
            }
            for (Object tileEntity : entities) {
                if (stale(session)) return null;
                long now = System.nanoTime();
                if (now - lastStopCheck >= 100000000L) {
                    if (stopRequested(session) || session.expired()) return null;
                    lastStopCheck = now;
                }
                // Census positions independently of the output budget. A later
                // filtered tile may conflict with a machine already serialized.
                if (tileEntity == null) continue;
                try {
                    PositionFields access = POSITION_FIELDS.get(tileEntity.getClass());
                    BlockPosition position = positionOf(tileEntity, dimension, access.fields);
                    if (position != null) {
                        BlockPosition first = seen.putIfAbsent(position, position);
                        if (first != null) {
                            first.duplicate = true;
                            position = first;
                        }
                    } else if (access.failure != null && failedDims.add(dimension)) {
                        logline(session, "position unavailable in dimension " + dimension
                                + " for " + tileEntity.getClass().getName() + ": " + access.failure);
                    }
                    if (rows.size() >= session.maxMachines || !isGregTechTile(tileEntity)) continue;
                    Object mte = mteOf(tileEntity);
                    if (mte == null) continue;
                    boolean excluded = session.multiblocksOnly && !(session.registeredMultiblocks == null
                            ? isMultiblockClass(mte) : session.registeredMultiblocks.matches(tileEntity, mte));
                    // A known registration from another pack can share the
                    // selected ID but belong to a different category. Never
                    // spend a requested row on that exact (ID, class) pair.
                    Set<Integer> otherCategory = session.skipPairs.get(mte.getClass().getName());
                    if (otherCategory != null && otherCategory.contains(metaTileId(tileEntity, mte))) excluded = true;
                    if (excluded || (session.filter != null && !session.filter.matches(tileEntity, mte))) {
                        if (excludedClasses.size() <= 512) excludedClasses.add(mte.getClass().getName());
                        // Count excluded siblings as negative evidence without serializing
                        // their fields or spending a slot needed by an exact class.
                        if (session.evidence != null && session.evidence.matches(tileEntity, mte)) {
                            classIdExcluded = true;
                        }
                        continue;
                    }
                    String json = position == null ? null : machineJson(session, mte, tileEntity, world, position);
                    if (json != null) {
                        rows.add(json);
                        emitted.add(position);
                    } else {
                        failedDims.add(dimension);
                    }
                } catch (RuntimeException | LinkageError error) {
                    if (failedDims.add(dimension)) logline(session, "tile snapshot failed in dimension "
                            + dimension + " for " + tileEntity.getClass().getName() + ": " + error);
                }
            }
        }
        StringBuilder machines = new StringBuilder();
        for (int i = 0; i < rows.size(); i++) {
            if (i > 0) machines.append(',');
            String row = rows.get(i);
            if (emitted.get(i).duplicate) {
                machines.append("{\"duplicatePosition\":true,").append(row, 1, row.length());
            } else {
                machines.append(row);
            }
        }
        StringBuilder omitted = new StringBuilder();
        if (excludedClasses.size() <= 512 && rows.size() < session.maxMachines) {
            omitted.append(",\"excludedClasses\":[");
            boolean firstClass = true;
            for (String name : excludedClasses) {
                if (!firstClass) omitted.append(',');
                firstClass = false;
                omitted.append(quote(name));
            }
            omitted.append(']');
        }
        return "{\"time\":" + System.currentTimeMillis()
            + (session.timeoutNanos > 0 ? ",\"elapsedMs\":"
                + ((System.nanoTime() - session.startedNanos) / 1000000L) : "")
            + ",\"tick\":" + tick
            + ",\"failedDims\":" + failedDims
            + ",\"probeProtocol\":21"
            + ",\"classIdExcluded\":" + classIdExcluded
            + omitted
            + ",\"missingDims\":" + missingDims
            + ",\"count\":" + rows.size()
            + ",\"machines\":[" + machines + "]}";
    }

    static Set<Integer> parseDims(String text) {
        Set<Integer> result = new HashSet<Integer>();
        for (String part : text.split(",")) {
            try {
                result.add(Integer.parseInt(part.trim()));
            } catch (Throwable ignored) {
            }
        }
        return result;
    }

    static String worldSummaries(Session session, Object server) {
        StringBuilder json = new StringBuilder();
        json.append("{\"mode\":\"worlds\",\"time\":").append(System.currentTimeMillis());
        json.append(",\"worlds\":[");
        boolean firstWorld = true;
        long lastStopCheck = System.nanoTime();
        for (Object world : worlds(server)) {
            if (stale(session)) return null;
            int dimension = dimensionOf(world);
            Collection<?> tileEntities = tileEntitiesSafe(session, world);
            if (tileEntities == null) {
                if (!firstWorld) json.append(',');
                firstWorld = false;
                json.append("{\"dim\":").append(dimension).append(",\"incomplete\":true}");
                continue;
            }
            int gtCount = 0;
            int mbCount = 0;
            Map<String, Integer> classes = new HashMap<String, Integer>();
            for (Object tileEntity : tileEntities) {
                if (stale(session)) return null;
                long now = System.nanoTime();
                if (now - lastStopCheck >= 100000000L) {
                    if (stopRequested(session)) return null;
                    lastStopCheck = now;
                }
                if (!isGregTechTile(tileEntity)) {
                    continue;
                }
                gtCount++;
                Object mte = mteOf(tileEntity);
                String name = mte == null ? "?" : mte.getClass().getSimpleName();
                classes.put(name, classes.containsKey(name) ? classes.get(name) + 1 : 1);
                if (isMultiblockClass(mte)) {
                    mbCount++;
                }
            }
            if (!firstWorld) {
                json.append(',');
            }
            firstWorld = false;
            json.append("{\"dim\":").append(dimension)
                .append(",\"tes\":").append(tileEntities.size())
                .append(",\"gtTes\":").append(gtCount)
                .append(",\"multiblocks\":").append(mbCount)
                .append(",\"classes\":{");
            boolean firstClass = true;
            for (Map.Entry<String, Integer> entry : classes.entrySet()) {
                if (!firstClass) {
                    json.append(',');
                }
                firstClass = false;
                json.append(quote(entry.getKey())).append(':').append(entry.getValue());
            }
            json.append("}}");
        }
        json.append(']');
        json.append('}');
        return json.toString();
    }

    /** Check the real GT host or an add-on subclass, never a foreign namesake. */
    static boolean isGregTechTile(Object tileEntity) {
        if (tileEntity == null) return false;
        for (Class<?> type = tileEntity.getClass(); type != null && type != Object.class;
             type = type.getSuperclass()) {
            String name = type.getName();
            if (name.equals("gregtech.api.metatileentity.BaseMetaTileEntity")
                || name.equals("gregtech.api.metatileentity.BaseMetaPipeEntity")) {
                return true;
            }
        }
        return false;
    }

    static int targetDimension(Session session) {
        if (session.dimFilter != null && !session.dimFilter.isEmpty()) {
            return session.dimFilter.iterator().next();
        }
        return Integer.MIN_VALUE;
    }

    static String errorJson(String message) {
        return "{\"status\":\"error\",\"message\":" + quote(message) + "}";
    }

    static Object findWorldByDim(Object server, int dimension) {
        for (Object world : worlds(server)) {
            if (dimensionOf(world) == dimension) {
                return world;
            }
        }
        return null;
    }

    static Boolean boolObject(Object value) {
        return value instanceof Boolean ? (Boolean) value : null;
    }

    static Object findTileEntity(Object world, int x, int y, int z) {
        Object chunk = findChunk(world, x, z);
        if (chunk == null) {
            return null;
        }
        Object map = fieldValue(chunk, "chunkTileEntityMap", "field_150816_i");
        if (!(map instanceof Map)) {
            return null;
        }
        int localX = x & 15;
        int localZ = z & 15;
        for (Object entry : ((Map<?, ?>) map).entrySet()) {
            Object key = ((Map.Entry<?, ?>) entry).getKey();
            Object value = ((Map.Entry<?, ?>) entry).getValue();
            Integer kx = intObject(fieldValue(key, "x", "chunkPosX", "field_151329_a"));
            Integer ky = intObject(fieldValue(key, "y", "chunkPosY", "field_151327_b"));
            Integer kz = intObject(fieldValue(key, "z", "chunkPosZ", "field_151328_c"));
            if (kx != null && kx == localX && ky != null && ky == y
                && kz != null && kz == localZ && value != null
                && Integer.valueOf(x).equals(intObject(fieldValue(value, "xCoord", "field_145851_c")))
                && Integer.valueOf(y).equals(intObject(fieldValue(value, "yCoord", "field_145848_d")))
                && Integer.valueOf(z).equals(intObject(fieldValue(value, "zCoord", "field_145849_e")))) {
                return value;
            }
        }
        return null;
    }

    static String chunkJson(Session session, Object world, int dimension) {
        Object chunk = findChunk(world, session.targetX, session.targetZ);
        if (chunk == null) {
            return errorJson("chunk is not loaded (dim " + dimension + " block "
                    + session.targetX + "," + session.targetZ + ")");
        }
        Integer chunkX = intObject(fieldValue(chunk, "xPosition", "field_76635_g"));
        Integer chunkZ = intObject(fieldValue(chunk, "zPosition", "field_76647_h"));
        if (chunkX == null) {
            chunkX = session.targetX >> 4;
        }
        if (chunkZ == null) {
            chunkZ = session.targetZ >> 4;
        }
        Boolean modified = boolObject(fieldValue(chunk, "field_76643_l", "isModified"));
        Boolean hasEntities = boolObject(fieldValue(chunk, "field_76644_m", "hasEntities"));
        Object tileEntityMap = fieldValue(chunk, "chunkTileEntityMap", "field_150816_i");
        int tileEntities = tileEntityMap instanceof Map ? ((Map<?, ?>) tileEntityMap).size() : -1;
        return "{\"mode\":\"chunk\",\"dim\":" + dimension
            + ",\"blockX\":" + session.targetX + ",\"blockZ\":" + session.targetZ
            + ",\"chunkX\":" + chunkX + ",\"chunkZ\":" + chunkZ
            + ",\"isModified\":" + (modified == null ? "null" : modified.toString())
            + ",\"hasEntities\":" + (hasEntities == null ? "null" : hasEntities.toString())
            + ",\"tileEntities\":" + tileEntities + "}";
    }

    static String teJson(Session session, Object world, int dimension) {
        Object chunk = findChunk(world, session.targetX, session.targetZ);
        if (chunk == null) {
            return errorJson("chunk is not loaded (dim " + dimension + " block "
                + session.targetX + "," + session.targetZ + "); refusing to load it");
        }
        Object tileEntity = findTileEntity(world, session.targetX, session.targetY,
            session.targetZ);
        if (tileEntity == null) {
            return errorJson("no tile entity at " + session.targetX + ","
                + session.targetY + "," + session.targetZ + " in dim " + dimension);
        }
        Object mte = mteOf(tileEntity);
        LinkedPayload fields = new LinkedPayload();
        if (mte != null) {
            appendFields(session, mte, fields);
        }
        appendFields(session, tileEntity, fields);
        Boolean modified = boolObject(fieldValue(chunk, "field_76643_l", "isModified"));
        return "{\"mode\":\"te\",\"dim\":" + dimension
            + ",\"x\":" + session.targetX + ",\"y\":" + session.targetY
            + ",\"z\":" + session.targetZ
            + ",\"teClass\":" + quote(tileEntity.getClass().getSimpleName())
            + ",\"mteClass\":" + quote(mte == null ? "" : mte.getClass().getSimpleName())
            + ",\"fullClass\":" + quote(mte == null ? "" : mte.getClass().getName())
            + ",\"mID\":" + metaTileId(tileEntity, mte)
            + ",\"chunkModified\":" + (modified == null ? "null" : modified.toString())
            + ",\"inventory\":" + inventoryJson(mte == null ? tileEntity : mte)
            + ",\"fields\":{" + fields.render() + "}}";
    }

    static String inspectLine(Session session, Object server) {
        int dimension = targetDimension(session);
        if (dimension == Integer.MIN_VALUE) {
            return errorJson("missing dim=... for inspect mode");
        }
        Object world = findWorldByDim(server, dimension);
        if (world == null) {
            return errorJson("dimension " + dimension + " is not loaded");
        }
        if ("chunk".equals(session.mode)) {
            return chunkJson(session, world, dimension);
        }
        return teJson(session, world, dimension);
    }

    static String inventoryJson(Object mte) {
        if (mte == null) {
            return "null";
        }
        Object inventory = fieldValue(mte, "mInventory", "inventory");
        if (!(inventory instanceof Object[])) {
            return "null";
        }
        Object[] items = (Object[]) inventory;
        int used = 0;
        long total = 0L;
        StringBuilder list = new StringBuilder();
        for (Object stack : items) {
            if (stack == null) {
                continue;
            }
            Object size = fieldValue(stack, "stackSize", "field_77994_a");
            // An optional mod can prevent reflection even on an inherited field.
            // A partial total cannot prove any equality, especially an empty slot.
            if (!(size instanceof Integer || size instanceof Short || size instanceof Byte || size instanceof Long)
                    || ((Number) size).longValue() > Integer.MAX_VALUE || ((Number) size).longValue() < 0L) {
                return "{\"slots\":" + items.length
                    + ",\"slotsUsed\":null,\"itemCount\":null,\"items\":[],\"incomplete\":true}";
            }
            int count = ((Number) size).intValue();
            if (count == 0) {
                continue;
            }
            used++;
            total += count;
            if (list.length() < 600) {
                Object item = methodValue(stack, "getItem", "func_77973_b");
                String itemName = item == null ? null
                    : stringMethod(item, "getUnlocalizedName", "func_77658_a", "getName");
                Integer damage = intMethodValue(stack, "getItemDamage", "func_77960_j");
                if (list.length() > 0) {
                    list.append(',');
                }
                list.append("{\"name\":").append(quote(itemName == null ? "?" : itemName))
                    .append(",\"count\":").append(count)
                    .append(",\"damage\":").append(damage == null ? 0 : damage).append('}');
            }
        }
        return "{\"slots\":" + items.length + ",\"slotsUsed\":" + used
            + ",\"itemCount\":" + total + ",\"items\":[" + list + "]}";
    }

    static String fluidValue(Object stack) {
        Object fluid = methodValue(stack, "getFluid", "func_151000_a");
        if (fluid == null) {
            return null;
        }
        // Forge's FluidStack.writeToNBT stores getName(); the unlocalised name
        // ("fluid.tile.water") never matches an offline value, so prefer getName
        // and only fall back for older/odd fluid implementations.
        String fluidName = stringMethod(fluid, "getName", "getUnlocalizedName");
        Object amount = fieldValue(stack, "amount", "field_77991_e");
        return "{\"fluid\":" + quote(fluidName == null ? "?" : fluidName)
            + ",\"amount\":" + (amount instanceof Number ? numberJson(amount) : "null") + "}";
    }

    static String stringMethod(Object target, String... names) {
        for (String name : names) {
            Object value = methodValue(target, name);
            if (value instanceof String) {
                return (String) value;
            }
        }
        return null;
    }

    /** Numeric meta tile id, or -1 when the tile entity cannot report one. */
    static int metaTileId(Object tileEntity, Object mte) {
        Object value = methodValue(tileEntity, "getMetaTileID", "getMetaTileId");
        if (value instanceof Number) {
            return ((Number) value).intValue();
        }
        Object field = fieldValue(tileEntity, "mID");
        if (field instanceof Number) {
            return ((Number) field).intValue();
        }
        if (mte != null) {
            field = fieldValue(mte, "mID");
            if (field instanceof Number) {
                return ((Number) field).intValue();
            }
        }
        return -1;
    }

    static final class BlockPosition {
        final int dim, x, y, z;
        boolean duplicate;

        BlockPosition(int dim, int x, int y, int z) {
            this.dim = dim; this.x = x; this.y = y; this.z = z;
        }
        @Override public int hashCode() {
            return ((dim * 31 + x) * 31 + y) * 31 + z;
        }
        @Override public boolean equals(Object other) {
            if (!(other instanceof BlockPosition)) return false;
            BlockPosition p = (BlockPosition) other;
            return dim == p.dim && x == p.x && y == p.y && z == p.z;
        }
    }

    static final class PositionFields {
        final Field[] fields;
        final String failure;

        PositionFields(Field[] fields, String failure) {
            this.fields = fields;
            this.failure = failure;
        }
    }

    // getField may resolve every field type on a mod's subclass. If an
    // optional dependency is missing, the vanilla parent may still provide
    // all coordinates. Cache failures too, once per class rather than per tile.
    static final ClassValue<PositionFields> POSITION_FIELDS = new ClassValue<PositionFields>() {
        protected PositionFields computeValue(Class<?> type) {
            String failure = null;
            for (Class<?> owner = type; owner != null; owner = owner.getSuperclass()) {
                try {
                    for (String[] names : new String[][] {{"xCoord", "yCoord", "zCoord"},
                            {"field_145851_c", "field_145848_d", "field_145849_e"}}) {
                        try {
                            Field[] fields = {owner.getField(names[0]), owner.getField(names[1]),
                                              owner.getField(names[2])};
                            for (Field field : fields) {
                                if (!Modifier.isPublic(field.getDeclaringClass().getModifiers())) {
                                    field.setAccessible(true);
                                }
                            }
                            return new PositionFields(fields, null);
                        } catch (NoSuchFieldException ignored) {}
                    }
                    break; // getField already searched the entire hierarchy.
                } catch (LinkageError | SecurityException error) {
                    failure = error.toString();
                }
            }
            return new PositionFields(new Field[0], failure);
        }
    };

    static BlockPosition positionOf(Object tileEntity, int dimension, Field[] fields) {
        if (fields.length == 3) {
            try {
                return new BlockPosition(dimension, fields[0].getInt(tileEntity),
                                        fields[1].getInt(tileEntity), fields[2].getInt(tileEntity));
            } catch (IllegalAccessException | IllegalArgumentException ignored) {}
        }
        if (!isGregTechTile(tileEntity)) return null;
        Integer x = intMethodValue(tileEntity, "getXCoord", "func_145834_a");
        Integer y = intMethodValue(tileEntity, "getYCoord", "func_145835_b");
        Integer z = intMethodValue(tileEntity, "getZCoord", "func_145839_c");
        if (x == null || y == null || z == null) {
            x = intObject(fieldValue(tileEntity, "xCoord", "field_145851_c"));
            y = intObject(fieldValue(tileEntity, "yCoord", "field_145848_d"));
            z = intObject(fieldValue(tileEntity, "zCoord", "field_145849_e"));
        }
        if (x == null || y == null || z == null) {
            return null;
        }

        return new BlockPosition(dimension, x, y, z);
    }

    static String machineJson(Session session, Object mte, Object tileEntity, Object world,
                              BlockPosition position) {
        int x = position.x, y = position.y, z = position.z, dimension = position.dim;
        LinkedPayload fields = new LinkedPayload();
        // Meta tile entity first: the backing tile entity only contributes
        // bookkeeping fields and must not starve or overwrite the machine schema.
        appendFields(session, mte, fields);
        appendFields(session, tileEntity, fields);
        if (fields.size() >= session.maxFields) {
            logline(session, "field cap reached for " + mte.getClass().getSimpleName()
                + " (" + session.maxFields + "), some fields were omitted");
        }

        Boolean chunkModified = null;
        Integer chunkX = null;
        Integer chunkZ = null;
        Object chunk = findChunk(world, x, z);
        if (chunk != null) {
            Object modified = fieldValue(chunk, "field_76643_l", "isModified");
            if (modified instanceof Boolean) {
                chunkModified = (Boolean) modified;
            }
            chunkX = intObject(fieldValue(chunk, "xPosition", "field_76635_g"));
            chunkZ = intObject(fieldValue(chunk, "zPosition", "field_76647_h"));
        }
        if (chunkX == null) {
            chunkX = x >> 4;
        }
        if (chunkZ == null) {
            chunkZ = z >> 4;
        }

        StringBuilder json = new StringBuilder();
        json.append("{\"class\":").append(quote(mte.getClass().getSimpleName()));
        json.append(",\"fullClass\":").append(quote(mte.getClass().getName()));
        json.append(",\"mID\":").append(metaTileId(tileEntity, mte));
        json.append(",\"dim\":").append(dimension);
        json.append(",\"x\":").append(x).append(",\"y\":").append(y).append(",\"z\":").append(z);
        json.append(",\"chunk\":[").append(chunkX).append(',').append(chunkZ).append(']');
        json.append(",\"chunkModified\":").append(chunkModified == null ? "null" : chunkModified.toString());
        json.append(",\"fields\":{").append(fields.render()).append('}');
        json.append(",\"inventory\":").append(inventoryJson(mte));
        json.append('}');
        return json.toString();
    }

    static Object findChunk(Object world, int x, int z) {
        int chunkX = x >> 4;
        int chunkZ = z >> 4;
        Object chunkProvider = methodValue(world, "getChunkProvider", "func_72863_F");
        if (chunkProvider == null) {
            chunkProvider = fieldValue(world, "chunkProvider", "field_72970_t");
        }
        if (chunkProvider == null) {
            return null;
        }
        long key = ((long) chunkX & 0xffffffffL) | (((long) chunkZ & 0xffffffffL) << 32);
        for (Class<?> type = chunkProvider.getClass(); type != null; type = type.getSuperclass()) {
            for (Field field : type.getDeclaredFields()) {
                if (Modifier.isStatic(field.getModifiers())) {
                    continue;
                }
                Object holder;
                try {
                    field.setAccessible(true);
                    holder = field.get(chunkProvider);
                } catch (Throwable ignored) {
                    continue;
                }
                if (holder == null) {
                    continue;
                }
                Object found = chunkFromHolder(holder, key, chunkX, chunkZ);
                if (found != null) {
                    return found;
                }
            }
        }
        return null;
    }

    static Object chunkFromHolder(Object holder, long key, int chunkX, int chunkZ) {
        if (holder instanceof Map) {
            Object value = ((Map<?, ?>) holder).get(Long.valueOf(key));
            if (isChunkAt(value, chunkX, chunkZ)) {
                return value;
            }
            for (Object entry : ((Map<?, ?>) holder).entrySet()) {
                Object candidate = ((Map.Entry<?, ?>) entry).getValue();
                if (isChunkAt(candidate, chunkX, chunkZ)) {
                    return candidate;
                }
            }
        }
        String[] getters = {"func_76164_a", "get"};
        for (String name : getters) {
            try {
                Method get = holder.getClass().getMethod(name, long.class);
                get.setAccessible(true);
                Object value = get.invoke(holder, key);
                if (isChunkAt(value, chunkX, chunkZ)) {
                    return value;
                }
            } catch (Throwable ignored) {
            }
        }
        try {
            Method get = holder.getClass().getMethod("get", Object.class);
            get.setAccessible(true);
            Object value = get.invoke(holder, Long.valueOf(key));
            if (isChunkAt(value, chunkX, chunkZ)) {
                return value;
            }
        } catch (Throwable ignored) {
        }
        if (holder instanceof Iterable) {
            for (Object candidate : (Iterable<?>) holder) {
                if (isChunkAt(candidate, chunkX, chunkZ)) {
                    return candidate;
                }
            }
        }
        return null;
    }

    static boolean isChunkAt(Object candidate, int chunkX, int chunkZ) {
        if (candidate == null) {
            return false;
        }
        Integer cx = intObject(fieldValue(candidate, "xPosition", "field_76635_g"));
        Integer cz = intObject(fieldValue(candidate, "zPosition", "field_76647_h"));
        return cx != null && cz != null && cx == chunkX && cz == chunkZ;
    }

    static Integer intMethodValue(Object target, String... names) {
        Object value = methodValue(target, names);
        return intObject(value);
    }

    static Integer intObject(Object value) {
        if (value instanceof Integer) {
            return (Integer) value;
        }
        if (value instanceof Number) {
            return ((Number) value).intValue();
        }
        return null;
    }

    /** Ordered JSON object builder: later writes to the same key win. */
    static final class LinkedPayload {
        final List<String> order = new ArrayList<String>();
        final Map<String, String> values = new HashMap<String, String>();
        private int written = 0;

        void put(String key, String value) {
            if (value == null) {
                return;
            }
            if (!values.containsKey(key)) {
                order.add(key);
                written++;
            }
            values.put(key, value);
        }

        boolean putIfAbsent(String key, String value) {
            if (value == null || values.containsKey(key)) {
                return false;
            }
            order.add(key);
            values.put(key, value);
            written++;
            return true;
        }

        int size() {
            return written;
        }

        String render() {
            StringBuilder builder = new StringBuilder();
            for (String key : order) {
                if (builder.length() > 0) {
                    builder.append(',');
                }
                builder.append(quote(key)).append(':').append(values.get(key));
            }
            return builder.toString();
        }
    }

    static void appendFields(Session session, Object subject, LinkedPayload fields) {
        if (subject == null) {
            return;
        }
        int delegates = 0;
        Class<?> type = subject.getClass();
        while (type != null && type != Object.class && fields.size() < session.maxFields) {
            for (Field field : type.getDeclaredFields()) {
                if (fields.size() >= session.maxFields) {
                    break;
                }
                if (Modifier.isStatic(field.getModifiers()) || field.isSynthetic()) {
                    continue;
                }
                String name = field.getName();
                if (name.equals("validFluidMap")) {
                    try {
                        field.setAccessible(true);
                        Object map = field.get(subject);
                        appendFluidMap(session, map, fields);
                    } catch (Throwable ignored) {
                    }
                    continue;
                }
                try {
                    field.setAccessible(true);
                    Object value = field.get(subject);
                    String entry = entryFor(name, value);
                    if (entry == null && value != null
                        && value.getClass().getName().contains("FluidStack")) {
                        entry = fluidValue(value);
                    }
                    if (entry != null) {
                        // Subclass fields are visited before superclass fields and MTE
                        // before TE: keep the first value so superclasses/TE cannot
                        // overwrite shadowed fields.
                        if (name.equals("lastShutDownReason")) {
                            fields.putIfAbsent("shutDownReason", entry);
                        } else {
                            fields.putIfAbsent(name, entry);
                        }
                        continue;
                    }
                    // One bounded level into a state holder (MTEForgeOfGods.data and
                    // friends): without this, multiblocks that keep their state in a
                    // delegate object report nothing at all in live mode.
                    if (session.expandDelegates && delegates < MAX_DELEGATE_OBJECTS
                        && isExpandableDelegate(value)) {
                        delegates++;
                        appendDelegate(session, name, value, fields);
                    }
                } catch (Throwable ignored) {
                }
            }
            type = type.getSuperclass();
        }
    }

    /**
     * Whether a field holds a small mod-side state holder worth expanding.
     *
     * Deliberately conservative: only plain objects from mod namespaces whose
     * class name looks like a data holder, never collections, arrays, engine
     * objects or JDK types.
     */
    static boolean isExpandableDelegate(Object value) {
        if (value == null) {
            return false;
        }
        Class<?> type = value.getClass();
        if (type.isArray() || value instanceof Collection || value instanceof Map) {
            return false;
        }
        if (value instanceof Number || value instanceof CharSequence
            || value instanceof Boolean || value instanceof Enum) {
            return false;
        }
        String name = type.getName();
        if (name.startsWith("java.") || name.startsWith("javax.") || name.startsWith("sun.")
            || name.startsWith("jdk.") || name.startsWith("net.minecraft.")
            || name.startsWith("net.minecraftforge.") || name.startsWith("io.netty.")
            || name.startsWith("cpw.") || name.startsWith("com.google.")
            || name.startsWith("org.apache.") || name.startsWith("scala.")
            || name.startsWith("gregtech.api.") || name.startsWith("gregtech.common.")) {
            return false;
        }
        String simple = type.getSimpleName();
        return simple.endsWith("Data") || simple.endsWith("Handler")
            || simple.endsWith("State") || simple.endsWith("Cache")
            || simple.endsWith("Storage") || simple.endsWith("Holder")
            || simple.endsWith("Stats") || simple.endsWith("Record")
            || simple.endsWith("Tracker") || simple.endsWith("Info")
            || simple.endsWith("Settings") || simple.endsWith("Config");
    }

    static int appendDelegate(Session session, String prefix, Object value,
                              LinkedPayload fields) {
        int added = 0;
        for (Field field : value.getClass().getDeclaredFields()) {
            if (added >= MAX_DELEGATE_FIELDS || fields.size() >= session.maxFields) {
                break;
            }
            if (Modifier.isStatic(field.getModifiers()) || field.isSynthetic()) {
                continue;
            }
            try {
                field.setAccessible(true);
                Object raw = field.get(value);
                String entry = entryFor(field.getName(), raw);
                if (entry == null) {
                    continue;
                }
                // Prefer the plain field name: the pack profile names the NBT key
                // after the delegate's field (ForgeOfGodsData.selectedFuelType ->
                // "selectedFuelType"), so a prefixed key would never match the
                // schema and would only show up as an unknown "extra" field. The
                // prefixed form is the fallback when the name is already taken.
                if (fields.putIfAbsent(field.getName(), entry)) {
                    added++;
                } else if (fields.putIfAbsent(prefix + "." + field.getName(), entry)) {
                    added++;
                }
            } catch (Throwable ignored) {
            }
        }
        return added;
    }

    static int appendFluidMap(Session session, Object map, LinkedPayload fields) {
        if (!(map instanceof Map) || ((Map<?, ?>) map).size() > 32) {
            return 0;
        }
        int count = 0;
        for (Map.Entry<?, ?> entry : ((Map<?, ?>) map).entrySet()) {
            if (fields.size() >= session.maxFields) {
                break;
            }
            String key = unlocalizedName(entry.getKey());
            if (key == null) {
                continue;
            }
            if (fields.putIfAbsent("stored." + key, numberJson(entry.getValue()))) {
                count++;
            }
        }
        return count;
    }

    static String unlocalizedName(Object fluid) {
        Object name = methodValue(fluid, "getUnlocalizedName");
        if (name instanceof String) {
            return (String) name;
        }
        return null;
    }

    static final String INVALID_NUMBER = "{\"$invalidNumber\":true}";

    static String entryFor(String name, Object value) {
        if (value == null) {
            return null;
        }
        if (value instanceof Boolean) {
            return value.toString();
        }
        if (value instanceof BigDecimal || atomicInteger(value)) return numberJson(value);
        if (value instanceof Integer || value instanceof Long || value instanceof Short
            || value instanceof Byte || value instanceof BigInteger) {
            return value.toString();
        }
        if (value instanceof Float || value instanceof Double) {
            double number = ((Number) value).doubleValue();
            if (Double.isNaN(number) || Double.isInfinite(number)) {
                return INVALID_NUMBER;
            }
            return Double.toString(number);
        }
        if (value instanceof String) {
            return quote((String) value);
        }
        if (value instanceof Enum) {
            return quote(((Enum<?>) value).name());
        }
        if (value.getClass().isArray()) {
            return arrayJson(value);
        }
        if (name.equals("shutDownReason") || name.equals("lastShutDownReason")
            || name.equals("checkRecipeResult")) {
            return "{\"key\":" + quote(reasonKey(value)) + '}';
        }
        // TecTech Parameters$Group$ParameterOut wraps a double (e.g. MTEQuantumComputer.availableData)
        if (value.getClass().getName().endsWith("ParameterOut")) {
            Object raw = methodValue(value, "get");
            if (raw instanceof Number) return numberJson(raw);
        }
        return null;
    }

    static String arrayJson(Object value) {
        int length = java.lang.reflect.Array.getLength(value);
        if (length > 64) {
            return null;
        }
        StringBuilder builder = new StringBuilder("[");
        for (int index = 0; index < length; index++) {
            Object item = java.lang.reflect.Array.get(value, index);
            if (builder.length() > 1) {
                builder.append(',');
            }
            if (item instanceof Number) {
                builder.append(numberJson(item));
            } else if (item instanceof String) {
                builder.append(quote((String) item));
            } else if (item instanceof Boolean) {
                builder.append(item.toString());
            } else {
                builder.append("null");
            }
        }
        builder.append(']');
        return builder.toString();
    }

    static String reasonKey(Object value) {
        for (String fieldName : new String[]{"key", "mKey"}) {
            Object key = fieldValue(value, fieldName);
            if (key instanceof String) {
                return (String) key;
            }
        }
        for (String methodName : new String[]{"getID", "getKey", "getUnlocalizedKey"}) {
            Object key = methodValue(value, methodName);
            if (key instanceof String) {
                return (String) key;
            }
        }
        return String.valueOf(value);
    }

    static boolean atomicInteger(Object value) {
        return value instanceof java.util.concurrent.atomic.AtomicInteger
            || value instanceof java.util.concurrent.atomic.AtomicLong
            || value instanceof java.util.concurrent.atomic.LongAdder
            || value instanceof java.util.concurrent.atomic.LongAccumulator;
    }

    static String numberJson(Object value) {
        if ((value instanceof Float || value instanceof Double)
                && !Double.isFinite(((Number) value).doubleValue())) {
            return INVALID_NUMBER;
        }
        if (value instanceof BigDecimal) {
            // A JSON decimal would round during ordinary JSON decoding. Keep the
            // exact decimal distinguishable from a string and from a binary float.
            return "{\"$decimal\":" + quote(value.toString()) + "}";
        }
        if (value instanceof Integer || value instanceof Long || value instanceof Short
                || value instanceof Byte || value instanceof BigInteger
                || value instanceof Float || value instanceof Double) return value.toString();
        if (atomicInteger(value)) return Long.toString(((Number) value).longValue());
        // A custom Number may not be representable by a double or a long.
        // Do not let two unreadable array elements compare as equal nulls.
        if (value instanceof Number) return INVALID_NUMBER;
        return quote(String.valueOf(value));
    }

    static String quote(String text) {
        StringBuilder builder = new StringBuilder(text.length() + 2);
        builder.append('"');
        for (int i = 0; i < text.length(); i++) {
            char ch = text.charAt(i);
            switch (ch) {
                case '"':
                    builder.append("\\\"");
                    break;
                case '\\':
                    builder.append("\\\\");
                    break;
                case '\n':
                    builder.append("\\n");
                    break;
                case '\r':
                    builder.append("\\r");
                    break;
                case '\t':
                    builder.append("\\t");
                    break;
                default:
                    if (ch < 0x20) {
                        builder.append(String.format("\\u%04x", (int) ch));
                    } else {
                        builder.append(ch);
                    }
            }
        }
        builder.append('"');
        return builder.toString();
    }

    static synchronized void writeLine(Session session, String line) {
        try {
            if (session != null && session.out != null && !session.closed) {
                // Output paths can span successive attaches.
                if (session.sessionTag != null && line.startsWith("{")) {
                    line = "{\"_session\":" + quote(session.sessionTag)
                            + (line.equals("{}") ? "}" : "," + line.substring(1));
                }
                session.out.println(line);
            }
        } catch (Throwable ignored) {
        }
    }

    static void closeStreams(Session session) {
        try {
            if (session.out != null) {
                session.out.flush();
                session.out.close();
            }
        } catch (Throwable ignored) {
        }
        try {
            if (session.log != null) {
                session.log.flush();
                session.log.close();
            }
        } catch (Throwable ignored) {
        }
    }

    static void closeQuietly(Session session) {
        session.closed = true;
        closeStreams(session);
    }
}
