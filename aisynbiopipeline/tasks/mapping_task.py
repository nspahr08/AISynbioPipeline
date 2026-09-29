"""
Celery task for running bowtie2 read mapping (workflows.mapping.map_reads).

This module configures the Celery app for the mapping worker.
This worker can be deployed anywhere with access to the Redis broker.
"""

import os
import sys
from pathlib import Path
from celery import states, Celery
from celery.exceptions import Ignore
from kombu import Exchange, Queue
from traceback import format_tb

from aisynbiopipeline.workflows import mapping

QUEUE = 'mapping'


# Configure Celery app
app = Celery(
    QUEUE,
    broker=os.getenv('CELERY_BROKER_URL', 'redis://bioseed_redis:6379/10'),
    backend=os.getenv('CELERY_RESULT_BACKEND', 'redis://bioseed_redis:6379/10')
)

# Configure Celery settings
app.conf.update(
    task_serializer='json',
    accept_content=['json'],
    result_serializer='json',
    timezone='UTC',
    enable_utc=True,
    task_track_started=True,
    task_time_limit=7200,  # 2 hour default timeout -- a single bowtie2 run against a small amplicon reference is fast
    worker_prefetch_multiplier=1,
    result_expires=86400,  # Results expire after 24 hours

    # IMPORTANT PART:
    task_default_queue=QUEUE,
    task_default_exchange=QUEUE,
    task_default_routing_key=QUEUE,

    task_queues=(
        Queue(QUEUE, Exchange(QUEUE), routing_key=QUEUE),
    ),

    task_routes={
        f'{QUEUE}.*': {'queue': QUEUE, 'routing_key': QUEUE},
    },
)


@app.task(bind=True, name=f"{QUEUE}.run")
def map_reads(self,
              fwd_reads,
              reference,
              output_dir,
              sample_name=None,
              reads_format=None,
              index_dir=None,
              rvs_reads=None,
              ):
    """
    Celery task to run bowtie2 mapping (workflows.mapping.map_reads).

    Always passes keep_index=True to the underlying workflow function: the
    index at `index_dir` is expected to already exist (built synchronously by
    the submitting pipeline script, e.g. pipeline/map_reads.py, before any
    task is dispatched, to avoid a build race across concurrent workers).
    """

    # --- Validate inputs ---
    required = {
        'fwd_reads': fwd_reads,
        'reference': reference,
        'output_dir': output_dir,
    }

    missing = [name for name, value in required.items() if value is None]
    if missing:
        msg = f"Missing required parameters: {', '.join(missing)}"
        self.update_state(state=states.FAILURE, meta={'error': msg})
        raise Ignore()

    def norm(x):
        return str(x) if isinstance(x, Path) else x

    # --- Update state: task started ---
    self.update_state(
        state=states.STARTED,
        meta={
            'fwd_reads': fwd_reads,
            'reference': reference,
            'output_dir': output_dir,
            'sample_name': sample_name,
            'reads_format': reads_format,
            'index_dir': index_dir,
            'rvs_reads': rvs_reads,
        }
    )

    # --- Run mapping ---
    try:
        bam_path = mapping.map_reads(
            fwd_reads=fwd_reads,
            reference=reference,
            output_dir=output_dir,
            rvs_reads=rvs_reads,
            keep_index=True,
            index_dir=index_dir,
            sample_name=sample_name,
            reads_format=reads_format,
        )
        result = norm(bam_path)
    except Exception as exc:
        self.update_state(
            state=states.FAILURE,
            meta={
                'exc_type': type(exc).__name__,
                'exc_message': str(exc),
                'traceback': format_tb(exc.__traceback__),
            }
        )
        raise exc

    return {"status": "success", "output": result}


if __name__ == "__main__":

    """Start the Celery worker."""

    print("=" * 70)
    print(f"Starting {QUEUE} Celery Worker")
    print("=" * 70)
    print("")
    print("Monitor at: http://poplar.cels.anl.gov:5555")
    print("=" * 70)
    print("")

    # A single bowtie2 run against a small amplicon reference is lightweight
    # (unlike breseq/fastp), so a higher concurrency than their --concurrency=2
    # is reasonable here. Adjust by editing this launcher, same as the other
    # per-task workers (not exposed as an external CLI flag anywhere in this repo).
    app.worker_main([
        'worker',
        '--loglevel=info',
        '--concurrency=4',
        f'--queues={QUEUE}',
        f'--hostname={QUEUE}_{sys.argv[1]}@%h'
    ])
