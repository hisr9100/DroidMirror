package com.droidmirror

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.hardware.display.DisplayManager
import android.hardware.display.VirtualDisplay
import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaFormat
import android.media.projection.MediaProjection
import android.media.projection.MediaProjectionManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.util.DisplayMetrics
import android.util.Log
import android.widget.Toast
import kotlin.math.roundToInt
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch

class ScreenCaptureService : Service() {

    private var mediaProjection: MediaProjection? = null
    @Volatile
    private var encoder: MediaCodec? = null
    private var virtualDisplay: VirtualDisplay? = null
    private val sender = StreamSender()
    private val scope = CoroutineScope(Dispatchers.IO)
    private var streamJob: Job? = null

    // Target encode frame rate, chosen on the phone before Start. Read from the
    // launch Intent so runStreaming (on a coroutine) can pick it up.
    private var fps = DEFAULT_FPS

    @Volatile
    private var running = false

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        startForegroundWithNotification()

        // Guard against duplicate starts: a second onStartCommand while we are
        // already streaming would launch a second runStreaming and crash with
        // EADDRINUSE when re-binding port 5000, tearing down the live session.
        if (running) {
            Log.w(TAG, "onStartCommand ignored: already streaming")
            return START_NOT_STICKY
        }

        val resultCode = intent?.getIntExtra(EXTRA_RESULT_CODE, 0) ?: return START_NOT_STICKY
        val data = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            intent.getParcelableExtra(EXTRA_DATA, Intent::class.java)
        } else {
            @Suppress("DEPRECATION")
            intent.getParcelableExtra(EXTRA_DATA)
        } ?: return START_NOT_STICKY

        fps = intent.getIntExtra(EXTRA_FPS, DEFAULT_FPS)

        val projectionManager = getSystemService(MediaProjectionManager::class.java)
        mediaProjection = projectionManager.getMediaProjection(resultCode, data)

        // When the PC disconnects (window closed or Disconnect pressed), stop
        // the whole service so screen sharing ends exactly like the STOP button.
        sender.onDisconnect = {
            Log.i(TAG, "PC disconnected -> stopping service (same as STOP)")
            stopSelf()
        }
        // The PC's 再接続 keeps the capture running; its new decoder can only
        // start from a keyframe, so ask for one now rather than at the next
        // periodic one (up to KEY_I_FRAME_INTERVAL away).
        sender.onReconnected = {
            Log.i(TAG, "PC reconnected -> requesting a keyframe")
            requestKeyFrame()
        }
        sender.onVersionMismatch = { pcVersion -> reportVersionMismatch(pcVersion) }

        running = true
        streamJob = scope.launch { runStreaming() }

        return START_NOT_STICKY
    }

    override fun onDestroy() {
        running = false
        scope.cancel()
        virtualDisplay?.release()
        encoder?.let { codec ->
            try { codec.stop() } catch (_: Exception) {}
            codec.release()
        }
        mediaProjection?.stop()
        sender.stop()
        super.onDestroy()
    }

    private fun startForegroundWithNotification() {
        val channelId = "droidmirror_channel"
        val channel = NotificationChannel(channelId, "DroidMirror", NotificationManager.IMPORTANCE_LOW)
        getSystemService(NotificationManager::class.java).createNotificationChannel(channel)

        val notification = Notification.Builder(this, channelId)
            .setContentTitle("DroidMirror")
            .setContentText("PCからの接続を待機中...")
            .setSmallIcon(android.R.drawable.ic_menu_camera)
            .build()

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(NOTIFICATION_ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION)
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }
    }

    private fun runStreaming() {
        try {
            // Block until the PC connects
            Log.i(TAG, "Waiting for PC to connect on port ${StreamSender.PORT} ...")
            sender.waitForConnection(fps)
            Log.i(TAG, "PC connected.")

            // Get screen dimensions
            val displayManager = getSystemService(DisplayManager::class.java)
            val display = displayManager.getDisplay(android.view.Display.DEFAULT_DISPLAY)
            if (display == null) {
                Log.e(TAG, "No default display, aborting")
                stopSelf()
                return
            }
            val metrics = DisplayMetrics()
            @Suppress("DEPRECATION")
            display.getRealMetrics(metrics)
            val width = metrics.widthPixels
            val height = metrics.heightPixels
            val density = metrics.densityDpi
            Log.i(TAG, "Screen ${width}x${height} @ ${density}dpi")

            // fps == UNLIMITED_FPS means "no cap": run the encoder at the
            // display's own refresh rate (e.g. 90/120Hz) so MediaProjection can
            // push every frame it produces. The refresh rate is the real
            // hardware ceiling, so this is as fast as the phone can go.
            val refreshRate = maxRefreshRate(display)
            val effectiveFps = if (fps == UNLIMITED_FPS) refreshRate else fps

            // Scale the bit budget with the frame rate so the extra frames do
            // not starve each frame of bits (which would drop quality). 30fps
            // keeps the original 8 Mbps; 60fps gets ~14 Mbps; higher refresh
            // rates in unlimited mode scale up from there.
            val bitRate = when {
                effectiveFps >= 90 -> 20_000_000
                effectiveFps >= 60 -> 14_000_000
                else -> 8_000_000
            }
            val fpsLabel = if (fps == UNLIMITED_FPS) "unlimited (${effectiveFps}Hz)" else "${fps}fps"
            Log.i(TAG, "Encoding at $fpsLabel, ${bitRate / 1_000_000} Mbps")

            // Configure H.264 encoder
            val format = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, width, height).apply {
                setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface)
                // Higher bitrate suits this full-resolution screen and reduces
                // rate-control quality dips that show up as stutter.
                setInteger(MediaFormat.KEY_BIT_RATE, bitRate)
                setInteger(MediaFormat.KEY_FRAME_RATE, effectiveFps)
                // TCP is lossless, so frequent keyframes are unnecessary. A large
                // interval avoids the periodic bandwidth spike (a full-res IDR
                // frame every second) that caused visible hitching over WiFi.
                setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 5)
                // Constant bitrate smooths the data rate sent over WiFi.
                setInteger(MediaFormat.KEY_BITRATE_MODE, MediaCodecInfo.EncoderCapabilities.BITRATE_MODE_CBR)
                setInteger(MediaFormat.KEY_PRIORITY, 0)
                // A surface encoder emits nothing while the screen is static.
                // Re-encoding the last frame periodically keeps a trickle of
                // data flowing, so the PC can treat silence as a dead link.
                setLong(MediaFormat.KEY_REPEAT_PREVIOUS_FRAME_AFTER, REPEAT_FRAME_AFTER_US)
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                    setInteger(MediaFormat.KEY_LATENCY, 0)
                }
            }

            val codec = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC)
            codec.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
            val inputSurface = codec.createInputSurface()
            codec.start()
            encoder = codec
            Log.i(TAG, "Encoder started.")

            // Android 14+ requires a registered callback before createVirtualDisplay.
            val mainHandler = Handler(Looper.getMainLooper())
            mediaProjection!!.registerCallback(object : MediaProjection.Callback() {
                override fun onStop() {
                    Log.i(TAG, "MediaProjection stopped by system/user")
                    stopSelf()
                }
            }, mainHandler)

            // Start capturing into the encoder's input surface
            virtualDisplay = mediaProjection!!.createVirtualDisplay(
                "DroidMirror",
                width, height, density,
                DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR,
                inputSurface,
                null, null
            )
            Log.i(TAG, "VirtualDisplay created, draining encoder...")

            // Drain encoded output and send over TCP
            val bufferInfo = MediaCodec.BufferInfo()
            var frameCount = 0
            var totalBytes = 0L
            while (running && !sender.connectionLost && !Thread.currentThread().isInterrupted) {
                val outputIndex = codec.dequeueOutputBuffer(bufferInfo, 10_000L)
                when {
                    outputIndex == MediaCodec.INFO_TRY_AGAIN_LATER -> continue
                    outputIndex == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED -> continue
                    outputIndex >= 0 -> {
                        val buffer = codec.getOutputBuffer(outputIndex)
                        if (buffer != null && bufferInfo.size > 0) {
                            val data = ByteArray(bufferInfo.size)
                            buffer.position(bufferInfo.offset)
                            buffer.get(data)
                            val isConfig = bufferInfo.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG != 0
                            val isKeyFrame = bufferInfo.flags and MediaCodec.BUFFER_FLAG_KEY_FRAME != 0
                            if (isConfig) {
                                Log.i(TAG, "Sending codec config (SPS/PPS), ${data.size} bytes")
                            }
                            sender.send(data, isConfig, isKeyFrame)
                            frameCount++
                            totalBytes += data.size
                            if (frameCount == 1 || frameCount % 60 == 0) {
                                Log.i(TAG, "Sent buffer #$frameCount, total ${totalBytes / 1024} KiB")
                            }
                        }
                        val isEos = bufferInfo.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0
                        codec.releaseOutputBuffer(outputIndex, false)
                        if (isEos) {
                            Log.i(TAG, "End of stream flag received")
                            break
                        }
                    }
                }
            }
            if (sender.connectionLost) {
                Log.i(TAG, "PC disconnected, stopping screen capture")
            }
        } catch (e: VersionMismatchException) {
            reportVersionMismatch(e.pcVersion)
        } catch (e: Exception) {
            // During teardown the codec is released while dequeueOutputBuffer is
            // blocking, which throws IllegalStateException. That is expected when
            // we are shutting down (running == false); only log unexpected ones.
            if (running) {
                Log.e(TAG, "Streaming failed", e)
            } else {
                Log.i(TAG, "Streaming stopped during teardown: ${e.message}")
            }
        }

        Log.i(TAG, "runStreaming finished, stopping service")
        stopSelf()
    }

    /**
     * The PC runs an incompatible version: sharing ends (the caller stops the
     * service). Shown on the app screen, and as a toast since the user is
     * usually in another app by now. Called from a background thread.
     */
    private fun reportVersionMismatch(pcVersion: String?) {
        val message = AppVersion.mismatchMessage(pcVersion)
        Log.w(TAG, message)
        CaptureErrors.report(message)
        Handler(Looper.getMainLooper()).post {
            Toast.makeText(applicationContext, message, Toast.LENGTH_LONG).show()
        }
    }

    /** Ask the encoder for a keyframe on its next frame. Called off the encoder thread. */
    private fun requestKeyFrame() {
        val codec = encoder ?: return
        try {
            codec.setParameters(Bundle().apply {
                putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME, 0)
            })
        } catch (e: IllegalStateException) {
            Log.w(TAG, "keyframe request failed: ${e.message}")
        }
    }

    /**
     * Fastest refresh rate the panel supports at its current resolution.
     *
     * Display.refreshRate is the *current* rate, and adaptive (LTPO) panels
     * such as the Pixel 8 Pro drop to 60Hz while idle, which is exactly when
     * the user taps Start. Reading it then configured "unlimited" as 60fps /
     * 14 Mbps on a 120Hz phone. The fastest mode is the real ceiling; the
     * panel switches up to it as soon as content moves.
     */
    private fun maxRefreshRate(display: android.view.Display): Int {
        val current = display.mode
        val fastest = display.supportedModes
            .filter {
                it.physicalWidth == current.physicalWidth &&
                    it.physicalHeight == current.physicalHeight
            }
            .maxOfOrNull { it.refreshRate }
            ?: display.refreshRate
        return fastest.roundToInt().coerceAtLeast(60)
    }

    companion object {
        private const val TAG = "DroidMirror"
        const val EXTRA_RESULT_CODE = "resultCode"
        const val EXTRA_DATA = "data"
        const val EXTRA_FPS = "fps"
        const val DEFAULT_FPS = 30
        // Sentinel for the "unlimited" option: encode at the display refresh rate.
        const val UNLIMITED_FPS = 0
        // Must stay well below the PC receiver's stall timeout.
        private const val REPEAT_FRAME_AFTER_US = 500_000L
        private const val NOTIFICATION_ID = 1
    }
}
