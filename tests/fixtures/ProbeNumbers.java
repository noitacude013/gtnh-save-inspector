import gregtech.api.metatileentity.BaseMetaTileEntity;
import java.math.BigInteger;

/** Exercise field reflection and the shipped JSON serializer in an isolated JVM. */
public class ProbeNumbers extends ProbeReview.Server {
    static class Numeric {
        public long units = (1L << 60) + 1;
        public String text = String.valueOf(units);
        public BigInteger total = new BigInteger(text);
        public BigInteger negative = BigInteger.ONE.shiftLeft(90).negate();
        public Object gauge;

        Numeric(boolean number) {
            gauge = number ? total : text;
        }
    }

    public static void main(String[] args) {
        LiveProbeAgent19.Session session = new LiveProbeAgent19.Session(
            1, System.out, null, null, null, "#15410", "machines", 100, 400,
            null, 0, 0, 0, 1, 1, false, false);
        LiveProbeAgent19.current = session;
        for (boolean number : new boolean[] {true, false}) {
            ProbeNumbers server = new ProbeNumbers();
            server.worldServers[0].loadedTileEntityList.add(
                new BaseMetaTileEntity(15410, 104, new Numeric(number)));
            System.out.println(LiveProbeAgent19.sample(session, server));
        }
    }
}
