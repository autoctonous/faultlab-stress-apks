package com.example.faultlab

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.Handler
import android.os.Looper

/**
 * Receives `am broadcast -n com.example.faultlab/.FaultReceiver`
 * with action TRIGGER and extras `fault` (fault id) + `fault_id` (unique
 * marker). Every fault runs on the main looper via `Handler.post` so the
 * receiver itself never blocks (and broadcast ANRs never pollute results).
 */
class FaultReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        when (intent.action) {
            ACTION_RESET -> FaultRunner.reset(context)
            ACTION_TRIGGER -> {
                val fault = intent.getStringExtra(EXTRA_FAULT) ?: return
                val faultId = intent.getStringExtra(EXTRA_FAULT_ID)
                    ?: "fault-${System.currentTimeMillis()}"
                val durationSec = intent.getIntExtra(EXTRA_DURATION_SEC, 30)
                val sizeMb = intent.getIntExtra(EXTRA_SIZE_MB, 96)
                val workers = intent.getIntExtra(EXTRA_WORKERS, 2)
                val rateMbS = intent.getIntExtra(EXTRA_RATE_MB_S, 12)
                if (fault in setOf(
                        "REMOTE_PROCESS_EXIT", "ANR_SERVICE",
                        "PERF_REMOTE_PROCESS", "PERF_REMOTE_CPU_LOAD",
                    )) {
                    // The system may have just started this process to
                    // deliver the broadcast: start the :remote service while
                    // the background-start grace window is still open.
                    FaultRunner.mark(faultId, fault)
                    runCatching {
                        FaultRunner.startRemoteService(
                            context,
                            mode = when (fault) {
                                "REMOTE_PROCESS_EXIT" -> "exit"
                                "ANR_SERVICE" -> "block"
                                "PERF_REMOTE_CPU_LOAD" -> "perf_cpu"
                                else -> "perf_idle"
                            },
                            faultId = faultId,
                            durationSec = durationSec,
                            workers = workers,
                        )
                    }
                    return
                }
                // Run on the main looper, after the receiver returns.
                Handler(Looper.getMainLooper()).post {
                    FaultRunner.trigger(
                        context.applicationContext, fault, faultId,
                        durationSec = durationSec,
                        sizeMb = sizeMb,
                        workers = workers,
                        rateMbS = rateMbS,
                    )
                }
            }
        }
    }

    companion object {
        const val ACTION_TRIGGER = "com.example.faultlab.TRIGGER"
        const val ACTION_RESET = "com.example.faultlab.RESET"
        const val EXTRA_FAULT = "fault"
        const val EXTRA_FAULT_ID = "fault_id"
        const val EXTRA_DURATION_SEC = "duration_sec"
        const val EXTRA_SIZE_MB = "size_mb"
        const val EXTRA_WORKERS = "workers"
        const val EXTRA_RATE_MB_S = "rate_mb_s"
    }
}
