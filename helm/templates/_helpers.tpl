{{/*
Expand the name of the chart.
*/}}
{{- define "tram.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "tram.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart label.
*/}}
{{- define "tram.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels.
*/}}
{{- define "tram.labels" -}}
helm.sh/chart: {{ include "tram.chart" . }}
{{ include "tram.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- with .Values.extraLabels }}
{{ toYaml . }}
{{- end }}
{{- end }}

{{/*
Selector labels.
*/}}
{{- define "tram.selectorLabels" -}}
app.kubernetes.io/name: {{ include "tram.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Full image reference for manager pods.
Falls back to the main image values when manager.image.repository is not set,
and falls back to .Chart.AppVersion when both image tags are empty.
*/}}
{{- define "tram.managerImage" -}}
{{- $reg  := .Values.manager.image.registry    | default .Values.image.registry -}}
{{- $repo := .Values.manager.image.repository  | default .Values.image.repository -}}
{{- $tag  := .Values.manager.image.tag         | default .Values.image.tag | default .Chart.AppVersion -}}
{{- if $reg }}{{ $reg }}/{{ end }}{{ $repo }}:{{ $tag }}
{{- end }}

{{/*
Full image reference for worker pods.
Falls back to the main image values when worker.image.repository is not set,
and falls back to .Chart.AppVersion when both image tags are empty.
*/}}
{{- define "tram.workerImage" -}}
{{- $reg  := .Values.worker.image.registry    | default .Values.image.registry -}}
{{- $repo := .Values.worker.image.repository  | default .Values.image.repository -}}
{{- $tag  := .Values.worker.image.tag         | default .Values.image.tag | default .Chart.AppVersion -}}
{{- if $reg }}{{ $reg }}/{{ end }}{{ $repo }}:{{ $tag }}
{{- end }}

{{/*
Chart-managed PostgreSQL credential secret name (GH #51).
Release-scoped (not fullname-scoped) so the tpl-evaluated default of
postgresql.auth.existingSecret in values.yaml resolves identically from the
Bitnami subchart context (which does not see the parent chart's
nameOverride/fullnameOverride).
*/}}
{{- define "tram.postgresSecretName" -}}
{{- printf "%s-postgres" .Release.Name -}}
{{- end }}

{{/*
Create the name of the service account to use.
*/}}
{{- define "tram.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "tram.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
Create the name of the worker service account (zero Kubernetes API RBAC).
*/}}
{{- define "tram.workerServiceAccountName" -}}
{{- $wsa := dict -}}
{{- with .Values.worker }}{{- with .serviceAccount }}{{- $wsa = . -}}{{- end }}{{- end -}}
{{- if ($wsa.create | default true) }}
{{- default (printf "%s-worker" (include "tram.fullname" .)) $wsa.name }}
{{- else }}
{{- default "default" $wsa.name }}
{{- end }}
{{- end }}
