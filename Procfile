# Production

# Note that this runs honcho, which in turn runs a second 'MultiProcfile'
# This better allows for multiple processes to be run simultaneously

web: honcho -f ProcfileMulti start
worker: python tabbycat/manage.py runworker notifications adjallocation venues
exports: python tabbycat/manage.py feedbackexport worker
notifier: python tabbycat/manage.py notifychanges
