package com.aitherium.aither;

import org.json.JSONObject;

/** Desktop JVM unit check for HomePresenceClient hashing & check-in payload contract. */
public class HomePresenceCheck {
    private static void assertEq(String label, Object want, Object got) {
        if ((want == null && got != null) || (want != null && !want.equals(got))) {
            throw new AssertionError(label + ": want=" + want + " got=" + got);
        }
    }

    public static void main(String[] args) throws Exception {
        // Wi-Fi SSID normalization strips Android quotes and matches backend SHA-256
        String h1 = HomePresenceClient.hashWifiId("\"SpectrumSetup-9D\"");
        String h2 = HomePresenceClient.hashWifiId("spectrumsetup-9d");
        assertEq("quoted wifi hash matches", h1, h2);
        assertEq("hash length 64", 64, h1.length());
        assertEq("unknown ssid empty", "", HomePresenceClient.hashWifiId("<unknown ssid>"));
        assertEq("blank ssid empty", "", HomePresenceClient.hashWifiId("  "));

        JSONObject p = HomePresenceClient.buildCheckinPayload(
                "fdev_phone1", "Pixel 9 Pro", "phone",
                34.0522, -118.2437, 12.5f, 84, true, "\"SpectrumSetup-9D\"", false);
        assertEq("device_id", "fdev_phone1", p.getString("device_id"));
        assertEq("device_kind", "phone", p.getString("device_kind"));
        assertEq("lat", 34.0522, p.getDouble("lat"));
        assertEq("lon", -118.2437, p.getDouble("lon"));
        assertEq("battery", 84, p.getInt("battery_pct"));
        assertEq("charging", true, p.getBoolean("charging"));
        assertEq("wifi_hash", h1, p.getString("wifi_hash"));
        assertEq("ack_ring", false, p.getBoolean("ack_ring"));

        JSONObject noLoc = HomePresenceClient.buildCheckinPayload(
                "fdev_phone2", "Pixel", "phone", null, null, null, null, false, "", true);
        assertEq("no lat", false, noLoc.has("lat"));
        assertEq("no wifi_hash", false, noLoc.has("wifi_hash"));
        assertEq("ack_ring true", true, noLoc.getBoolean("ack_ring"));

        System.out.println("HomePresenceCheck: PASS (12 assertions)");
    }
}
