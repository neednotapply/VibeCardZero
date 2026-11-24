// Prints an Android phone's saved Wi-Fi networks, passwords included, as one line of JSON.
//
// tools/wifi-export.py --phone builds this into a .dex, copies it to the phone over ADB, runs
// it once with `app_process` as the shell user and deletes it. Android grants the shell user
// READ_WIFI_CREDENTIAL, so this needs no root and no app on the phone. Nothing is written on
// the phone: the networks only travel back over the ADB connection.
//
// It calls the Wi-Fi service directly (IWifiManager.getPrivilegedConfiguredNetworks, the call
// behind WifiManager's system API of that name), since app_process has no app Context. The
// call's arguments changed across Android versions, so they are filled in by type.

import android.content.AttributionSource;
import android.net.wifi.WifiConfiguration;
import android.os.Build;
import android.os.Bundle;
import android.os.IBinder;
import android.os.Process;
import java.lang.reflect.Method;
import java.util.BitSet;
import java.util.List;
import org.json.JSONArray;
import org.json.JSONObject;

public final class WifiDump {
    private static final String SHELL = "com.android.shell";

    public static void main(String[] args) throws Exception {
        IBinder binder = (IBinder) Class.forName("android.os.ServiceManager")
                .getMethod("getService", String.class).invoke(null, "wifi");
        Object wifi = Class.forName("android.net.wifi.IWifiManager$Stub")
                .getMethod("asInterface", IBinder.class).invoke(null, binder);
        Method get = null;
        for (Method m : wifi.getClass().getMethods()) {
            if (m.getName().equals("getPrivilegedConfiguredNetworks")) {
                get = m;
            }
        }
        if (get == null) {
            throw new IllegalStateException("this Android has no getPrivilegedConfiguredNetworks");
        }
        Class<?>[] types = get.getParameterTypes();
        Object[] call = new Object[types.length];
        boolean first = true;                 // (packageName, featureId, extras) on Android 13+
        for (int i = 0; i < types.length; i++) {
            if (types[i] == String.class) {
                call[i] = first ? SHELL : null;
                first = false;
            } else if (types[i] == Bundle.class) {
                call[i] = extras();
            }
        }
        Object slice = get.invoke(wifi, call);
        List<?> list = (List<?>) slice.getClass().getMethod("getList").invoke(slice);
        JSONArray out = new JSONArray();
        for (Object o : list) {
            out.put(describe((WifiConfiguration) o));
        }
        System.out.println(new JSONObject().put("sdk", Build.VERSION.SDK_INT)
                .put("model", Build.MODEL).put("networks", out).toString());
    }

    /** Android 12+ wants to know who is asking (WifiManager.EXTRA_PARAM_KEY_ATTRIBUTION_SOURCE). */
    private static Bundle extras() {
        Bundle b = new Bundle();
        if (Build.VERSION.SDK_INT >= 31) {
            String key = "EXTRA_PARAM_KEY_ATTRIBUTION_SOURCE";
            try {
                key = (String) Class.forName("android.net.wifi.WifiManager")
                        .getField("EXTRA_PARAM_KEY_ATTRIBUTION_SOURCE").get(null);
            } catch (ReflectiveOperationException ignored) {
                // the name above is the field's value
            }
            b.putParcelable(key, new AttributionSource.Builder(Process.myUid())
                    .setPackageName(SHELL).build());
        }
        return b;
    }

    private static JSONObject describe(WifiConfiguration c) throws Exception {
        JSONObject j = new JSONObject();
        j.put("ssid", c.SSID);                     // "quoted text", or hex digits if not UTF-8
        j.put("psk", c.preSharedKey);              // "quoted passphrase" or 64 hex digits
        if (c.wepKeys != null && c.wepTxKeyIndex >= 0 && c.wepTxKeyIndex < c.wepKeys.length) {
            j.put("wep", c.wepKeys[c.wepTxKeyIndex]);
        }
        JSONArray km = new JSONArray();            // WifiConfiguration.KeyMgmt bits
        BitSet bits = c.allowedKeyManagement;
        for (int i = bits.nextSetBit(0); i >= 0; i = bits.nextSetBit(i + 1)) {
            km.put(i);
        }
        j.put("km", km);
        j.put("hidden", c.hiddenSSID);
        j.put("passpoint", c.isPasspoint());
        j.put("eap", c.enterpriseConfig != null && c.enterpriseConfig.getEapMethod() != -1);
        try {                                      // the user's "Auto-connect" switch
            j.put("autojoin", c.getClass().getField("allowAutojoin").getBoolean(c));
        } catch (ReflectiveOperationException ignored) {
            // older Android: every saved network joins by itself
        }
        try {                                      // Android 12+: one entry per security type
            JSONArray t = new JSONArray();
            for (Object p : (List<?>) c.getClass().getMethod("getSecurityParamsList").invoke(c)) {
                t.put(new JSONArray().put(invoke(p, "getSecurityType"))
                        .put(invoke(p, "isAddedByAutoUpgrade")).put(invoke(p, "isEnabled")));
            }
            j.put("types", t);
        } catch (ReflectiveOperationException ignored) {
            // the key management bits are enough
        }
        try {
            Object status = c.getClass().getMethod("getNetworkSelectionStatus").invoke(c);
            j.put("joined", invoke(status, "hasEverConnected"));
        } catch (ReflectiveOperationException ignored) {
            // unknown
        }
        return j;
    }

    private static Object invoke(Object o, String name) throws ReflectiveOperationException {
        return o.getClass().getMethod(name).invoke(o);
    }
}
