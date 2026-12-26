import gregtech.api.metatileentity.BaseMetaTileEntity;

/** Run inside a throwaway JVM without the OptionalMod class at runtime. */
public class ProbeIsolation {
    public static class OptionalMod {}

    public static class Foreign {
        public int xCoord = 30, yCoord = 49, zCoord = 104;
        public OptionalMod optional;
    }

    public static class Inherited extends ProbeReview.Block {
        public OptionalMod optional;
    }

    public static class BrokenHost extends BaseMetaTileEntity {
        public OptionalMod optional;
        BrokenHost() { super(15410, 30, new Object()); }
    }

    static void sample(Object foreign, int cap, boolean foreignFirst) {
        ProbeReview.Server server = new ProbeReview.Server();
        ProbeReview.World world = server.worldServers[0];
        if (foreignFirst) world.loadedTileEntityList.add(foreign);
        world.loadedTileEntityList.add(new BaseMetaTileEntity(15410, 104, new Object()));
        if (!foreignFirst) world.loadedTileEntityList.add(foreign);
        ProbePositions.sample(server, "#15410", cap);
    }

    public static void main(String[] args) throws Exception {
        sample(new Foreign(), 500, false);
        sample(new Foreign(), 1, false);
        sample(new Inherited(), 1, false);
        sample(new BrokenHost(), 500, true);

        // The agent must expire independently of a reader or attach helper.
        LiveProbeAgent20.current = null;
        LiveProbeAgent20.agentmain("out=" + args[0] + ";interval=60000;timeoutNanos=50000000", null);
        long start = System.nanoTime();
        while (LiveProbeAgent20.current != null) {
            if (System.nanoTime() - start > 5000000000L) throw new AssertionError("agent did not stop");
            Thread.sleep(10);
        }
    }
}
