import gregtech.api.metatileentity.BaseMetaTileEntity;
import java.lang.instrument.Instrumentation;
import java.lang.reflect.Proxy;

/** Run the embedded sampler in this disposable JVM without an attach. */
public class ProbeEvidence extends ProbeReview.Server {
    static class Stack { public int stackSize = 64; }
    static class Missing {}
    static class OptionalStack extends Stack { public Missing optional; }
    static class Controller {
        public int mProgresstime = 25;
        public Object[] mInventory;
        Controller(Object... items) { mInventory = items; }
    }

    ProbeEvidence(Controller controller) {
        worldServers[0].loadedTileEntityList.add(new BaseMetaTileEntity(15410, 104, controller));
    }

    static int calls;

    public static ProbeEvidence lookup() {
        // Missing at startup, one sample, then another gap within five seconds.
        calls++;
        if (calls == 1 || calls == 3 || calls == 4) return null;
        return new ProbeEvidence(new Controller(new Stack(), null));
    }

    public static void main(String[] args) {
        LiveProbeAgent19.Session s = new LiveProbeAgent19.Session(1, System.out, null, null,
            null, "#15410", "machines", 100, 400, null, 0, 0, 0, 1, 3, false, false);
        LiveProbeAgent19.current = s;
        OptionalStack broken = new OptionalStack();
        if (broken.stackSize != 64) throw new AssertionError();
        for (Controller controller : new Controller[] {
                new Controller(null, null), new Controller(new Stack(), null),
                new Controller(broken, null), new Controller(new Stack(), broken)}) {
            System.out.println(LiveProbeAgent19.sample(s, new ProbeEvidence(controller)));
        }
        LiveProbeAgent19.mcClass = ProbeEvidence.class;
        if (!LiveProbeAgent19.loop(s)) throw new AssertionError();

        // A transient error during server discovery cannot quietly skip a frame.
        LiveProbeAgent19.inst = (Instrumentation) Proxy.newProxyInstance(
            ProbeEvidence.class.getClassLoader(), new Class<?>[] {Instrumentation.class},
            (proxy, method, params) -> {
                LiveProbeAgent19.inst = null;
                throw new LinkageError("optional server type");
            });
        s.samples = 0;
        if (!LiveProbeAgent19.loop(s)) throw new AssertionError();
    }
}
