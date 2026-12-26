// A standalone test double for the packaged agent, run only in a disposable JVM.
package net.minecraft.server;

import gregtech.api.metatileentity.BaseMetaTileEntity;
import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

public final class MinecraftServer {
    public static MinecraftServer singleton;
    public final WorldServer[] worldServers = {new WorldServer(180), new WorldServer(93)};

    public static class MTEMultiBlockBase {
        public int mProgresstime = 25, mMaxProgresstime = 60, mEUt = -128;
        public volatile long mTotalRunTime = 5000;
        public Object[] mInventory = new Object[2];
    }

    public static final class Position {
        public final int x;
        public int y = 49, z = 8;

        Position(int blockX) {
            x = blockX & 15;
        }
    }

    public static final class Chunk {
        public final int xPosition, zPosition;
        public boolean isModified = true;
        public final Map<Position, Object> chunkTileEntityMap = new HashMap<>();

        Chunk(int x, int z) {
            xPosition = x;
            zPosition = z;
        }
    }

    public static final class WorldServer {
        public final int dimensionId;
        public final Object provider = this, chunkProvider = this;
        public final Map<Long, Chunk> loaded = new HashMap<>();
        public final List<BaseMetaTileEntity> loadedTileEntityList = new ArrayList<>();
        private final Chunk base = new Chunk(6, 6);

        WorldServer(int dim) {
            dimensionId = dim;
            loaded.put(0L, new Chunk(0, 0));
            loaded.put((6L << 32) | 6L, base);
        }

        void add(int id, int x, Object machine) {
            BaseMetaTileEntity block = new BaseMetaTileEntity(id, x, machine);
            loadedTileEntityList.add(block);
            base.chunkTileEntityMap.put(new Position(x), block);
        }
    }

    public int getTickCounter() {
        return (int) (System.currentTimeMillis() / 50);
    }

    private void tick() {
        for (WorldServer world : worldServers) {
            for (BaseMetaTileEntity block : world.loadedTileEntityList) {
                if (block.metaTileEntity instanceof MTEMultiBlockBase) {
                    ((MTEMultiBlockBase) block.metaTileEntity).mTotalRunTime++;
                }
            }
        }
    }

    public static void main(String[] args) throws Exception {
        singleton = new MinecraftServer();
        WorldServer base = singleton.worldServers[0];
        base.add(91, 102, new gregtech.api.metatileentity.implementations.MTEHatchMuffler());
        base.add(15410, 104, new tectech.thing.metaTileEntity.multi.MTEEyeOfHarmony());
        base.add(9403, 105, new gregtech.common.tileentities.machines.multi.purification.MTEPurificationUnitClarifier());
        base.add(15331, 107, new tectech.thing.metaTileEntity.multi.MTEResearchStation());
        base.add(790, 108, new gtPlusPlus.xmod.gregtech.common.tileentities.machines.multi.processing.MTEIndustrialCentrifuge());
        singleton.worldServers[1].add(15311, 106, new tectech.thing.metaTileEntity.multi.MTEQuantumComputer());

        Thread ticks = new Thread(() -> {
            try {
                while (true) {
                    Thread.sleep(50);
                    singleton.tick();
                }
            } catch (InterruptedException done) {
                Thread.currentThread().interrupt();
            }
        });
        ticks.setDaemon(true);
        ticks.start();
        Files.createFile(Path.of("ready"));
        // Closing stdin ends this JVM, including when the test driver exits.
        BufferedReader input = new BufferedReader(new InputStreamReader(System.in));
        while (input.readLine() != null) {
            long count = Thread.getAllStackTraces().keySet().stream()
                .filter(t -> t.isAlive() && t.getName().equals("gtnh-save-inspector-probe")).count();
            System.out.println(count);
        }
    }
}
