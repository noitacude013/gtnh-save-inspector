import gregtech.api.metatileentity.BaseMetaTileEntity;

/** Exercise the shipped agent without attaching to any running process. */
public class ProbePositions {
    static class Machine {}

    static void sample(ProbeReview.Server server, String filter, int cap) {
        LiveProbeAgent19.Session session = new LiveProbeAgent19.Session(1, null, null, null, "test",
            filter, "machines", cap, 400, null, 0, 0, 0, 100, 1, false, false);
        LiveProbeAgent19.current = session;
        System.out.println(LiveProbeAgent19.sample(session, server));
    }

    public static void main(String[] args) {
        ProbeReview.Server server = new ProbeReview.Server();
        ProbeReview.World world = server.worldServers[0];
        world.loadedTileEntityList.add(new BaseMetaTileEntity(15410, 104, new Machine()));
        world.loadedTileEntityList.add(new BaseMetaTileEntity(15410, 105, new Machine()));
        world.loadedTileEntityList.add(new BaseMetaTileEntity(15311, 104, new Machine()));
        sample(server, null, 10);
        sample(server, "#15410", 10);
        sample(server, null, 1);
    }
}
