# MQTT

*Configure cameras to publish object positions, and watch what arrives.*

**Where:** the **MQTT** item in the nav. Two tabs: Server and History.
**Compose profile:** `docker compose --profile mqtt up -d` (adds `mqtt-broker` and `mqtt-tls`).

Verkada cameras can publish live bounding boxes for every tracked person, vehicle and animal to an MQTT broker, about eight messages a second per object. Setting that up by hand is a sequence of steps that all fail the same way: the camera connects and never publishes. This page checks each precondition and names the one that is wrong.

## Two ways to run it

- **Built in.** vFusion runs the broker, generates the certificate authority and credentials, points cameras at itself, and can therefore show what it receives: the live view, the noise filter and the history.
- **External.** You already have a broker. vFusion pushes the configuration to cameras and stops there. The requirements a broker must meet are listed on the page, each paired with the symptom you get without it.

## Server tab

A checklist, then a configurator:

1. Broker certificate generated
2. Broker reachable from vFusion
3. Camera online
4. People analytics enabled
5. Occupancy Trends line drawn
6. Already pointed at this broker

Then, per camera: see the exact request before sending it, push the configuration, and read it back. Counters for the broker, cameras publishing, data and messages reconcile with each other.

![MQTT, server](images/mqtt-server.png)

**Live view.** A still from the camera with the tracked boxes drawn on it and a walking figure for each person, plus an estimated latency.

**Noise filter.** Cameras report things that are not there. Measured over 227 tracks on one camera, 221 never moved more than 2% of the frame and clustered in the same three spots. Every false positive was under 0.6% of the frame; every real detection over 2.6%. So the default filter is area, movement is optional, and the page previews exactly which tracks a threshold would remove before you apply it.

## History tab

One row per object: its path, how long it stayed, and a replay beside the footage it came from, with a timeline and a nudge control to align the two.

**Objects still in frame appear first**, marked in green with a duration that is still counting. The file only gains a row when something leaves, so without this the longest event on a camera was the one History could not show you: a subject that has been in view for eight minutes is, by definition, still in view. Those rows come from memory and are written to the file once, when the object finally goes. A backend restart loses an in-progress track, which is the honest cost of not rewriting a file as a number climbs.

![MQTT, history](images/mqtt-history.png)

## Letting something else read the stream

vFusion is not the only thing that can use live positions: a floor-plan viewer, a home-automation bridge, a script. Give each one its own **reader** account rather than the cameras' credentials, which vFusion generates and never shows.

In `.env`:

```
MQTT_READERS=floorplan:a-long-random-password
```

Several are separated by commas. Names are letters, digits, `.`, `_` and `-`; a password cannot contain a comma or a space. Then `docker compose up -d backend` and `docker compose restart mqtt-broker`: the backend writes the accounts at its start, and mosquitto reads them only at its own. Cameras reconnect by themselves within a minute or so.

- A reader can subscribe to `/occupancy_trend/tracks` and do nothing else. It cannot publish, so it cannot feed made-up boxes to vFusion or to another reader. The broker's access list (`mqtt/acl`, generated) is what enforces that.
- Readers survive a password rotation in the Server tab: rotating changes the cameras' account, not theirs.
- The broker publishes no plain MQTT port on the host. A reader on the same machine joins vFusion's compose network (`vfusion_default`, as an external network in its own compose file) and connects to `mqtt://mqtt-broker:1883`. One elsewhere on the network connects the way a camera does: MQTT over WebSocket Secure on port 443, trusting `mqtt/certs/root_ca.pem`.
- Removing a reader from `MQTT_READERS` and restarting both containers removes its access.

## What a broker has to do

Reverse-engineered from packet captures and confirmed against Verkada's setup guide. None of it is discoverable from the API.

- Accept MQTT over WebSocket Secure, not raw MQTT over TLS.
- Terminate a TLS 1.3-only ClientHello with post-quantum key share (X25519MLKEM768).
- Be given the **CA**, not the server certificate, on the camera; the CA must carry `basicConstraints=CA:TRUE`; the leaf needs `extendedKeyUsage=serverAuth` and a SAN that contains the exact address the camera is told.
- Listen on 443, 123 or 53. Verkada accepts no other port.
- Require a username and password. Without both, Verkada returns 200 and stores nothing.
- The camera needs people analytics on and an Occupancy Trends line drawn, or it connects and sits silent.
- Publishes arrive on `/occupancy_trend/tracks`. A camera reconnects only when its configuration *changes*.

## How it is built

- `mqtt/mosquitto.conf` and `mqtt/nginx.conf` — the broker and the TLS/WSS terminator on port 443.
- `backend/app/mqtt/provision.py` — certificates, credentials, reader accounts and the broker's access list generated in-process, so nobody runs openssl or mosquitto_passwd by hand.
- `backend/app/mqtt/ingest.py` — subscribes to the firehose and keeps live state in memory; tracks expire on a timer because there is no "object left" message.
- `backend/app/mqtt/history.py` — tracks, not messages, appended to a file on the assets volume.
