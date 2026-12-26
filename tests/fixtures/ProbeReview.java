// Probe regression harness. It runs in its own JVM, without attaching to a game.
import java.lang.instrument.Instrumentation;
import java.lang.reflect.Proxy;
import java.util.*;

class LiveProbeAgent14 {
    static class Session {}
    static volatile Session current = new Session();
}

class LiveProbeAgent15 {
    static class Session {}
    static volatile Session current = new Session();
}

class LiveProbeAgent16 {
    static class Session {}
    static volatile Session current = new Session();
}

class LiveProbeAgent17 {
    static class Session {}
    static volatile Session current = new Session();
}

class LiveProbeAgent18 {
    static class Session {}
    static volatile Session current = new Session();
}

public class ProbeReview {
    static class Stack { public int stackSize = 1500000000; }
    static class Inventory { public Object[] mInventory = {new Stack(), new Stack()}; }
    static class Position { public int x = 8, y = 49, z = 8; }
    static class Block { public int xCoord = 104, yCoord = 49, zCoord = 104; }
    static class Chunk {
        public int xPosition = 6, zPosition = 6;
        public Map<Position, Block> chunkTileEntityMap = new HashMap<>();
    }
    static class Provider {
        public Map<Long, Chunk> loaded = new HashMap<>();
        public Object get(long key) { return loaded.get(key); }
    }
    static class World {
        public int dimensionId;
        public Object provider = this;
        public Provider chunkProvider = new Provider();
        public List<Object> loadedTileEntityList = new ArrayList<>();
        World(int id) { dimensionId = id; }
    }
    static class Server {
        public World[] worldServers = {new World(93), new World(180)};
    }

    public static void main(String[] args) {
        Server server = new Server();
        World world = server.worldServers[0];
        world.loadedTileEntityList = new ArrayList<Object>() {
            public Iterator<Object> iterator() { throw new ConcurrentModificationException(); }
        };
        LiveProbeAgent19.Session session = new LiveProbeAgent19.Session(1, null, null, null, "test",
            null, "machines", 500, 400, new HashSet<>(Arrays.asList(180, 93, 999, -1)),
            104, 49, 104, 100, 1, true, false);
        LiveProbeAgent19.current = session;
        System.out.println(LiveProbeAgent19.sample(session, server));
        System.out.println(LiveProbeAgent19.worldSummaries(session, server));
        System.out.println(LiveProbeAgent19.inventoryJson(new Inventory()));
        System.out.println(LiveProbeAgent19.arrayJson(new double[] {Double.NaN, 1, Double.POSITIVE_INFINITY}));

        Chunk base = new Chunk();
        Block block = new Block();
        base.chunkTileEntityMap.put(new Position(), block);
        world.chunkProvider.loaded.put((6L << 32) | 6, base);
        world.chunkProvider.loaded.put((7L << 32) | 7, base);
        if (LiveProbeAgent19.findChunk(world, 120, 120) != null
                || LiveProbeAgent19.findTileEntity(world, 120, 49, 120) != null
                || LiveProbeAgent19.findTileEntity(world, 104, 49, 104) != block)
            throw new AssertionError("chunk lookup");
        block.xCoord = 120;
        if (LiveProbeAgent19.findTileEntity(world, 104, 49, 104) != null)
            throw new AssertionError("stale block");

        LiveProbeAgent19.inst = (Instrumentation) Proxy.newProxyInstance(
            ProbeReview.class.getClassLoader(), new Class<?>[] {Instrumentation.class},
            (proxy, method, params) -> new Class<?>[] {
                LiveProbeAgent14.class, LiveProbeAgent15.class, LiveProbeAgent16.class, LiveProbeAgent17.class,
                LiveProbeAgent18.class});
        LiveProbeAgent19.retirePreviousAgent(session);
        if (LiveProbeAgent14.current != null || LiveProbeAgent15.current != null
                || LiveProbeAgent16.current != null || LiveProbeAgent17.current != null
                || LiveProbeAgent18.current != null || LiveProbeAgent19.current != session)
            throw new AssertionError("agent handover");
    }
}
