# Docker file lists all the commands needed to setup a fresh linux instance to
# run the application specified. docker-compose does not use this.

# Grab a python image
FROM python:3.11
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

# Set git to use HTTPS (SSH is often blocked by firewalls)
RUN git config --global url."https://".insteadOf git://

# Install our node/python requirements from their manifests only, before
# copying the rest of the code, so these layers stay cached until the
# dependencies themselves change (rather than being redone on every commit)
COPY .nvmrc package.json package-lock.json Pipfile Pipfile.lock /tcd/
RUN nvm install && nvm use
RUN pip install --upgrade pip
RUN pip install pipenv
RUN pipenv install --system --deploy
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
