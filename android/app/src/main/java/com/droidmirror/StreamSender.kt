package com.droidmirror

import android.util.Log
import java.io.IOException
import java.io.OutputStream
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket

class StreamSender {
    private var serverSocket: ServerSocket? = null
    private var clientSocket: Socket? = null
    private var outputStream: OutputStream? = null
    private var monitorThread: Thread? = null
    private val broadcaster = DiscoveryBroadcaster()

    /**
     * Set once the PC disconnects (write failure or the monitor thread sees the
     * socket close). The encode/drain loop polls this to stop promptly.
     */
    @Volatile
    var connectionLost = false
        private set

    /** True while we are tearing down on purpose, so the monitor stays quiet. */
    @Volatile
    private var stopping = false

    /** Invoked from the monitor thread when the PC closes the connection. */
    var onDisconnect: (() -> Unit)? = null

    /** Blocks until the PC connects. Call from a background thread.
     *  [fps] is the chosen frame rate (0 = unlimited), announced in the
     *  discovery broadcast so the PC can report the measured rate. */
    fun waitForConnection(fps: Int) {
        connectionLost = false
        stopping = false
        // SO_REUSEADDR lets us re-bind immediately after a restart instead of
        // failing with EADDRINUSE while the previous socket is in TIME_WAIT.
        val server = ServerSocket()
        server.reuseAddress = true
        server.bind(InetSocketAddress(PORT))
        serverSocket = server
        Log.i(TAG, "ServerSocket listening on $PORT, waiting for accept...")
        broadcaster.start(fps)
        val socket = server.accept()
        broadcaster.stop()
        socket.tcpNoDelay = true
        clientSocket = socket
        outputStream = socket.getOutputStream()
        Log.i(TAG, "Accepted connection from ${socket.inetAddress?.hostAddress}")
        startDisconnectMonitor(socket)
    }

    /**
     * Watches the (receive-only) PC connection for a close. The PC never sends
     * data, so read() simply blocks until the PC closes, then returns -1 (FIN)
     * or throws (RST). This detects a PC-side disconnect even when the screen
     * is static and no frames are flowing, which a write-only check misses.
     */
    private fun startDisconnectMonitor(socket: Socket) {
        val t = Thread {
            try {
                val input = socket.getInputStream()
                val buf = ByteArray(256)
                while (!stopping) {
                    if (input.read(buf) < 0) break
                }
            } catch (e: IOException) {
                if (!stopping) Log.i(TAG, "Disconnect monitor read error: ${e.message}")
            }
            if (!stopping) {
                Log.i(TAG, "PC closed the connection (detected by monitor)")
                connectionLost = true
                onDisconnect?.invoke()
            }
        }
        t.isDaemon = true
        t.name = "DroidMirror-DisconnectMonitor"
        monitorThread = t
        t.start()
    }

    fun send(data: ByteArray, offset: Int = 0, length: Int = data.size) {
        try {
            outputStream?.write(data, offset, length)
            outputStream?.flush()
        } catch (e: IOException) {
            Log.w(TAG, "send failed (PC disconnected?): ${e.message}")
            connectionLost = true
        }
    }

    fun stop() {
        stopping = true
        broadcaster.stop()
        try { outputStream?.close() } catch (_: IOException) {}
        try { clientSocket?.close() } catch (_: IOException) {}
        try { serverSocket?.close() } catch (_: IOException) {}
        outputStream = null
        clientSocket = null
        serverSocket = null
        Log.i(TAG, "StreamSender stopped")
    }

    companion object {
        const val PORT = 5000
        private const val TAG = "DroidMirror"
    }
}
