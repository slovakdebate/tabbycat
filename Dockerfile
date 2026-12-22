# Docker file lists all the commands needed to setup a fresh linux instance to
# run the application specified. docker-compose does not use this.

# Grab a python image
FROM python:3.15
SHELL ["/bin/bash", "--login", "-c"]

# Just needed for all things python (note this is setting an env variable)
ENV PYTHONUNBUFFERED 1
# Needed for correct settings input
ENV IN_DOCKER 1

# Setup Node/NPM
RUN apt-get update
RUN apt-get install -y curl nginx gettext
RUN curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.39.7/install.sh | bash

WORKDIR /tcd

# Which channel layer/cache to use. SDA runs Redis in production, so the Redis
# packages are installed by default (upstream defaults to PostgreSQL).
ARG TABBYCAT_USE_REDIS_CHANNELS_CACHE=1
ENV TABBYCAT_USE_REDIS_CHANNELS_CACHE=${TABBYCAT_USE_REDIS_CHANNELS_CACHE}

# Set git to use HTTPS (SSH is often blocked by firewalls)
RUN git config --global url."https://".insteadOf git://

# Install our node/python requirements from their manifests only, before
# copying the rest of the code, so these layers stay cached until the
# dependencies themselves change (rather than being redone on every commit)
COPY .nvmrc package.json package-lock.json Pipfile Pipfile.lock /tcd/
COPY bin/pipenv-install-redis-channels-cache.sh /tcd/bin/
RUN nvm install && nvm use
RUN pip install --upgrade pip
RUN pip install pipenv
RUN pipenv install --system --deploy \
    && ./bin/pipenv-install-redis-channels-cache.sh --deploy
RUN npm ci

# Copy all our files into the baseimage
COPY . /tcd/

# Compile all the static files
# compilejsi18n must run before `npm run build` (its cp-i18n step copies
# locale/jsi18n/** into static/jsi18n), otherwise the served gettext catalogs
# stay as stale as the committed files and .po/.mo edits never reach the browser.
RUN cd tabbycat && python manage.py compilemessages
RUN python ./tabbycat/manage.py compilejsi18n
RUN npm run build
RUN python ./tabbycat/manage.py collectstatic --noinput -v 0

# Nginx workers must be able to traverse and read the collected root assets.
RUN chmod a+rx /tcd /tcd/tabbycat /tcd/tabbycat/staticfiles /tcd/tabbycat/staticfiles/root \
    && chmod a+r /tcd/tabbycat/staticfiles/root/robots.txt \
                 /tcd/tabbycat/staticfiles/root/favicon.ico \
                 /tcd/tabbycat/staticfiles/root/navigatorPush.service.js
