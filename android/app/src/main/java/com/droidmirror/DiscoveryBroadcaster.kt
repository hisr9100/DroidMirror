package com.droidmirror

import android.util.Log
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress

/**
 * Announces this phone's presence on the LAN via periodic UDP broadcast so the
 * PC can auto-discover and connect without the user typing an IP address.
 */
class DiscoveryBroadcaster {
    private var thread: Thread? = null

    @Volatile
    private var running = false

    fun start(fps: Int) {
        if (running) return
        running = true
        val t = Thread {
            var socket: DatagramSocket? = null
            try {
                socket = DatagramSocket()
                socket.broadcast = true
                // Append the chosen fps (0 = unlimited) so the PC can show the
                // measured frame rate in unlimited mode, and our version so it
                // can refuse an incompatible phone. The base token stays a
                // prefix so older receivers that match it still discover us.
                val payload = "$MESSAGE|fps=$fps|ver=${AppVersion.name}".toByteArray()
                val address = InetAddress.getByName("255.255.255.255")
                val packet = DatagramPacket(payload, payload.size, address, PORT)
                while (running) {
                    try {
                        socket.send(packet)
                    } catch (e: Exception) {
                        Log.w(TAG, "Broadcast send failed: ${e.message}")
                    }
                    Thread.sleep(INTERVAL_MS)
                }
            } catch (e: Exception) {
                Log.w(TAG, "DiscoveryBroadcaster failed: ${e.message}")
            } finally {
                socket?.close()
            }
        }
        t.isDaemon = true
        t.name = "DroidMirror-DiscoveryBroadcaster"
        thread = t
        t.start()
        Log.i(TAG, "DiscoveryBroadcaster started")
    }

    fun stop() {
        running = false
        thread?.interrupt()
        thread = null
        Log.i(TAG, "DiscoveryBroadcaster stopped")
    }

    companion object {
        const val PORT = 5001
        const val MESSAGE = "DROIDMIRROR_HELLO_V1"
        private const val INTERVAL_MS = 1000L
        private const val TAG = "DroidMirror"
    }
}
