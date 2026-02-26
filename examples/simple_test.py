# name: simple_test
# interval: 10
# requires:

import logging
import random

logger = logging.getLogger(__name__)

# Simple test metrics
test_gauge = Gauge('value', 'A test gauge value', labelnames=['type'])
test_counter = Counter('requests_total', 'Total test requests', labelnames=['status'])

def collect(registry):
    """Collect test metrics."""
    # Set random gauge values
    test_gauge.labels(type='random').set(random.random() * 100)
    test_gauge.labels(type='fixed').set(42)

    # Increment counter
    test_counter.labels(status='success').inc()

    logger.debug("Collected test metrics")
