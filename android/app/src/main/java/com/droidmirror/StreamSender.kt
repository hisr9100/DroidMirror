package com.droidmirror

import android.os.SystemClock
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
    private var watchdogThread: Thread? = null
    private val broadcaster = DiscoveryBroadcaster()

    /** When the in-flight write began (elapsedRealtime ms), or 0 when idle. */
    @Volatile
    private var writeStartedAt = 0L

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
        startSendWatchdog(socket)
    }

    /**
     * Java socket writes have no timeout: if the WiFi link silently dies, the
     * write blocks until the kernel gives up on retransmits (15+ minutes),
     * freezing the encoder loop and the PC's mirror the whole time. Closing
     * the socket from here unblocks the write with an IOException instead.
     */
    private fun startSendWatchdog(socket: Socket) {
        val t = Thread {
            try {
                while (!stopping && !connectionLost) {
                    Thread.sleep(WATCHDOG_INTERVAL_MS)
                    val started = writeStartedAt
                    if (started != 0L &&
                        SystemClock.elapsedRealtime() - started > SEND_STALL_TIMEOUT_MS
                    ) {
                        Log.w(TAG, "send blocked > ${SEND_STALL_TIMEOUT_MS}ms, closing stalled connection")
                        connectionLost = true
                        try { socket.close() } catch (_: IOException) {}
                        break
                    }
                }
            } catch (_: InterruptedException) {
            }
        }
        t.isDaemon = true
        t.name = "DroidMirror-SendWatchdog"
        watchdogThread = t
        t.start()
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
        writeStartedAt = SystemClock.elapsedRealtime()
        try {
            outputStream?.write(data, offset, length)
            outputStream?.flush()
        } catch (e: IOException) {
            Log.w(TAG, "send failed (PC disconnected?): ${e.message}")
            connectionLost = true
        } finally {
            writeStartedAt = 0L
        }
    }

    fun stop() {
        stopping = true
        broadcaster.stop()
        watchdogThread?.interrupt()
        watchdogThread = null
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
        private const val WATCHDOG_INTERVAL_MS = 500L
        private const val SEND_STALL_TIMEOUT_MS = 5_000L
    }
}
