// Minimal public fields used by the live fixture. No game classes are needed.
package gregtech.api.metatileentity;

public class BaseMetaTileEntity {
    public final int mID, xCoord;
    public int yCoord = 49, zCoord = 104;
    public final Object metaTileEntity;

    public BaseMetaTileEntity(int id, int x, Object machine) {
        mID = id;
        xCoord = x;
        metaTileEntity = machine;
    }
}
