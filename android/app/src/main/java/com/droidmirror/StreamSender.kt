package com.droidmirror

import android.os.SystemClock
import android.util.Log
import java.io.IOException
import java.io.OutputStream
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket

class StreamSender {
    /** One PC connection. The monitor, watchdog and send() act only on their own. */
    private class Connection(val socket: Socket, val output: OutputStream) {
        /** The PC sent [RECONNECT_REQUEST] before closing: keep sharing and wait for it. */
        @Volatile
        var reconnectRequested = false
    }

    private val lock = Any()
    private var serverSocket: ServerSocket? = null

    /** The live PC connection, or null while none is (re)connected. */
    @Volatile
    private var connection: Connection? = null
    private var watchdogThread: Thread? = null
    private val broadcaster = DiscoveryBroadcaster()
    private var fps = 0

    /** When the in-flight write began (elapsedRealtime ms), or 0 when idle. */
    @Volatile
    private var writeStartedAt = 0L

    /**
     * The encoder emits its codec config (SPS/PPS) only once, at start. Kept so
     * it can go out again ahead of the first keyframe after a reconnect.
     */
    @Volatile
    private var codecConfig: ByteArray? = null

    /** After a reconnect, drop frames until a keyframe: the PC's new decoder needs one. */
    @Volatile
    private var awaitingKeyFrame = false

    /**
     * Set once the PC is gone for good (it closed without asking to reconnect,
     * the link stalled, or it never came back). The encode/drain loop polls
     * this to stop promptly.
     */
    @Volatile
    var connectionLost = false
        private set

    /** True while we are tearing down on purpose, so the monitor stays quiet. */
    @Volatile
    private var stopping = false

    /** Invoked from a background thread when the PC is gone for good. */
    var onDisconnect: (() -> Unit)? = null

    /** Invoked from a background thread when the PC has reconnected; the encoder should emit a keyframe. */
    var onReconnected: (() -> Unit)? = null

    /** Blocks until the PC connects. Call from a background thread.
     *  [fps] is the chosen frame rate (0 = unlimited), announced in the
     *  discovery broadcast so the PC can report the measured rate. */
    fun waitForConnection(fps: Int) {
        connectionLost = false
        stopping = false
        awaitingKeyFrame = false
        this.fps = fps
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
        attach(socket)
    }

    /** Make [socket] the live connection. False if we are already stopping. */
    private fun attach(socket: Socket): Boolean {
        socket.tcpNoDelay = true
        val conn = Connection(socket, socket.getOutputStream())
        synchronized(lock) {
            if (stopping) {
                try { socket.close() } catch (_: IOException) {}
                return false
            }
            connection = conn
        }
        Log.i(TAG, "Accepted connection from ${socket.inetAddress?.hostAddress}")
        startDisconnectMonitor(conn)
        startSendWatchdog(conn)
        return true
    }

    /**
     * [conn]'s PC side is gone (closed, reset or stalled). Safe from any
     * thread; only the first call for a connection acts. If the PC asked to
     * reconnect, keep the capture running and wait for it; otherwise the
     * session is over.
     */
    private fun connectionDropped(conn: Connection) {
        val reconnect = synchronized(lock) {
            if (connection !== conn) return
            connection = null
            val again = conn.reconnectRequested && !stopping
            if (!again) connectionLost = true
            again
        }
        try { conn.socket.close() } catch (_: IOException) {}
        if (reconnect) {
            Log.i(TAG, "PC asked to reconnect, keeping the capture running")
            startReconnectWait()
        } else if (!stopping) {
            onDisconnect?.invoke()
        }
    }

    /**
     * Accept the PC's next connection on the still-open server socket, off the
     * encoder thread so it keeps draining (and dropping) frames meanwhile. The
     * PC reconnects straight away; if it has not within the timeout, it is not
     * coming back, so end the session as a plain disconnect would.
     */
    private fun startReconnectWait() {
        val server = serverSocket
        val t = Thread {
            try {
                if (server == null) throw IOException("server socket closed")
                server.soTimeout = RECONNECT_TIMEOUT_MS
                // Also let a PC that lost track of us find us again.
                broadcaster.start(fps)
                val socket = server.accept()
                broadcaster.stop()
                // Before the connection goes live, so no stale P-frame slips out.
                awaitingKeyFrame = true
                if (attach(socket)) {
                    Log.i(TAG, "PC reconnected")
                    onReconnected?.invoke()
                }
            } catch (e: IOException) {
                broadcaster.stop()
                if (!stopping) {
                    Log.i(TAG, "PC did not reconnect: ${e.message}")
                    connectionLost = true
                    onDisconnect?.invoke()
                }
            }
        }
        t.isDaemon = true
        t.name = "DroidMirror-ReconnectWait"
        t.start()
    }

    /**
     * Java socket writes have no timeout: if the WiFi link silently dies, the
     * write blocks until the kernel gives up on retransmits (15+ minutes),
     * freezing the encoder loop and the PC's mirror the whole time. Closing
     * the socket from here unblocks the write with an IOException instead.
     */
    private fun startSendWatchdog(conn: Connection) {
        val t = Thread {
            try {
                while (!stopping && connection === conn) {
                    Thread.sleep(WATCHDOG_INTERVAL_MS)
                    val started = writeStartedAt
                    if (started != 0L &&
                        SystemClock.elapsedRealtime() - started > SEND_STALL_TIMEOUT_MS
                    ) {
                        Log.w(TAG, "send blocked > ${SEND_STALL_TIMEOUT_MS}ms, closing stalled connection")
                        connectionDropped(conn)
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
     * Watches the PC connection for a close. The PC sends nothing except a
     * single [RECONNECT_REQUEST] byte right before it closes to reconnect, so
     * read() simply blocks until then and returns -1 (FIN) or throws (RST).
     * This detects a PC-side disconnect even when the screen is static and no
     * frames are flowing, which a write-only check misses.
     */
    private fun startDisconnectMonitor(conn: Connection) {
        val t = Thread {
            try {
                val input = conn.socket.getInputStream()
                val buf = ByteArray(256)
                while (!stopping) {
                    val n = input.read(buf)
                    if (n < 0) break
                    for (i in 0 until n) {
                        if (buf[i] == RECONNECT_REQUEST) conn.reconnectRequested = true
                    }
                }
            } catch (e: IOException) {
                if (!stopping && connection === conn) Log.i(TAG, "Disconnect monitor read error: ${e.message}")
            }
            if (!stopping) {
                if (connection === conn) Log.i(TAG, "PC closed the connection (detected by monitor)")
                connectionDropped(conn)
            }
        }
        t.isDaemon = true
        t.name = "DroidMirror-DisconnectMonitor"
        t.start()
    }

    /**
     * Send one encoder output buffer. Dropped while the PC is reconnecting;
     * right after it reconnects, dropped until a keyframe, which goes out
     * behind the saved codec config so the PC's fresh decoder can start.
     */
    fun send(data: ByteArray, isConfig: Boolean = false, isKeyFrame: Boolean = false) {
        if (isConfig) codecConfig = data
        val conn = connection ?: return
        if (awaitingKeyFrame) {
            if (!isKeyFrame) return
            awaitingKeyFrame = false
            val config = codecConfig
            if (config != null && !write(conn, config)) return
        }
        write(conn, data)
    }

    private fun write(conn: Connection, data: ByteArray): Boolean {
        writeStartedAt = SystemClock.elapsedRealtime()
        try {
            conn.output.write(data)
            conn.output.flush()
            return true
        } catch (e: IOException) {
            Log.w(TAG, "send failed (PC disconnected?): ${e.message}")
            connectionDropped(conn)
            return false
        } finally {
            writeStartedAt = 0L
        }
    }

    fun stop() {
        val conn = synchronized(lock) {
            stopping = true
            val live = connection
            connection = null
            live
        }
        broadcaster.stop()
        watchdogThread?.interrupt()
        watchdogThread = null
        if (conn != null) {
            try { conn.output.close() } catch (_: IOException) {}
            try { conn.socket.close() } catch (_: IOException) {}
        }
        try { serverSocket?.close() } catch (_: IOException) {}
        serverSocket = null
        Log.i(TAG, "StreamSender stopped")
    }

    companion object {
        const val PORT = 5000
        private const val TAG = "DroidMirror"
        private const val WATCHDOG_INTERVAL_MS = 500L
        private const val SEND_STALL_TIMEOUT_MS = 5_000L
        /** How long to keep sharing while the PC reconnects. */
        private const val RECONNECT_TIMEOUT_MS = 15_000
        /** Sent by the PC right before it closes, to reconnect rather than end sharing. */
        private const val RECONNECT_REQUEST = 'R'.code.toByte()
    }
}
