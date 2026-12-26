import gregtech.api.metatileentity.BaseMetaTileEntity;
import java.math.BigDecimal;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.atomic.AtomicLong;

/** Real agentmain and session parser, with only a synthetic in-process server. */
public class ProbeCoverage {
    public static final ProbeCoverage singleton = new ProbeCoverage();
    public final Object[] worldServers = {this};
    public final int dimensionId = 180;
    public final Object provider = this;
    public final List<Object> loadedTileEntityList = new ArrayList<>();

    public static class Extension { public int mProgresstime = 1; }
    public static class Fluid { public String getName() { return "water"; } }
    public static class MissingFluidStack { public Fluid getFluid() { return new Fluid(); } }
    public static class LongFluidStack extends MissingFluidStack { public long amount = 1L << 32; }
    public static class ParameterOut { public long value = (1L << 60) + 1; public long get() { return value; } }
    public static class DecimalParameterOut {
        public BigDecimal get() { return BigDecimal.ZERO; }
    }
    public static class DecimalFluidStack extends MissingFluidStack {
        public BigDecimal amount = new BigDecimal("0.0");
    }
    public static class DecimalMeasure {
        public DecimalFluidStack big = new DecimalFluidStack();
        public DecimalParameterOut prec = new DecimalParameterOut();
        public BigDecimal exact = new BigDecimal("1.000000000000000001");
        public AtomicLong[] counters = {new AtomicLong((1L << 60) + 1)};
    }
    public static class UnsupportedMeasure {
        public double scalar = Double.NaN;
        public float[] limits = {Float.NEGATIVE_INFINITY, Float.POSITIVE_INFINITY};
        public Number[] counters = {new Number() {
            public int intValue() { return 0; }
            public long longValue() { return 0; }
            public float floatValue() { return 0; }
            public double doubleValue() { return 0; }
        }};
    }
    public static class Measure {
        public LongFluidStack big = new LongFluidStack();
        public ParameterOut prec = new ParameterOut();
        public BigDecimal[] decimals = {new BigDecimal("1.000000000000000001")};
        public Object missing;
    }

    void add(int id, Object machine) {
        loadedTileEntityList.add(new BaseMetaTileEntity(id, 104 + loadedTileEntityList.size(), machine));
    }

    public static void main(String[] args) throws Exception {
        for (int i = 1; i < args.length; i++) {
            String[] parts = args[i].split(":", 2);
            Object machine;
            switch (parts[1]) {
                case "extension": machine = new Extension(); break;
                case "measure": machine = new Measure(); break;
                case "decimal": machine = new DecimalMeasure(); break;
                case "increment":
                    DecimalMeasure counter = new DecimalMeasure();
                    counter.counters[0].incrementAndGet();
                    machine = counter;
                    break;
                case "unsupported": machine = new UnsupportedMeasure(); break;
                case "missing":
                    Measure gap = new Measure();
                    gap.missing = new MissingFluidStack();
                    machine = gap;
                    break;
                case "changed":
                    Measure changed = new Measure();
                    changed.big.amount = 0;
                    changed.prec.value--;
                    changed.decimals[0] = new BigDecimal("1.0");
                    machine = changed;
                    break;
                default: machine = Class.forName(parts[1]).getDeclaredConstructor().newInstance();
            }
            singleton.add(Integer.parseInt(parts[0]), machine);
        }
        LiveProbeAgent20.mcClass = ProbeCoverage.class;
        LiveProbeAgent20.agentmain("out=frames.jsonl;interval=100;samples=1" + args[0], null);
        long deadline = System.nanoTime() + 5000000000L;
        while (LiveProbeAgent20.current != null) {
            if (System.nanoTime() >= deadline) throw new AssertionError("agent did not finish");
            Thread.sleep(5);
        }
    }
}
