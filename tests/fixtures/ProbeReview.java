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

class LiveProbeAgent19 {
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
        LiveProbeAgent20.Session session = new LiveProbeAgent20.Session(1, null, null, null, "test",
            null, "machines", 500, 400, new HashSet<>(Arrays.asList(180, 93, 999, -1)),
            104, 49, 104, 100, 1, true, false);
        LiveProbeAgent20.current = session;
        System.out.println(LiveProbeAgent20.sample(session, server));
        System.out.println(LiveProbeAgent20.worldSummaries(session, server));
        System.out.println(LiveProbeAgent20.inventoryJson(new Inventory()));
        System.out.println(LiveProbeAgent20.arrayJson(new double[] {Double.NaN, 1, Double.POSITIVE_INFINITY}));

        Chunk base = new Chunk();
        Block block = new Block();
        base.chunkTileEntityMap.put(new Position(), block);
        world.chunkProvider.loaded.put((6L << 32) | 6, base);
        world.chunkProvider.loaded.put((7L << 32) | 7, base);
        if (LiveProbeAgent20.findChunk(world, 120, 120) != null
                || LiveProbeAgent20.findTileEntity(world, 120, 49, 120) != null
                || LiveProbeAgent20.findTileEntity(world, 104, 49, 104) != block)
            throw new AssertionError("chunk lookup");
        block.xCoord = 120;
        if (LiveProbeAgent20.findTileEntity(world, 104, 49, 104) != null)
            throw new AssertionError("stale block");

        LiveProbeAgent20.inst = (Instrumentation) Proxy.newProxyInstance(
            ProbeReview.class.getClassLoader(), new Class<?>[] {Instrumentation.class},
            (proxy, method, params) -> new Class<?>[] {
                LiveProbeAgent14.class, LiveProbeAgent15.class, LiveProbeAgent16.class, LiveProbeAgent17.class,
                LiveProbeAgent18.class, LiveProbeAgent19.class});
        LiveProbeAgent20.retirePreviousAgent(session);
        if (LiveProbeAgent14.current != null || LiveProbeAgent15.current != null
                || LiveProbeAgent16.current != null || LiveProbeAgent17.current != null
                || LiveProbeAgent18.current != null || LiveProbeAgent19.current != null
                || LiveProbeAgent20.current != session)
            throw new AssertionError("agent handover");
    }
}
