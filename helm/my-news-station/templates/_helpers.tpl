{{- define "mns.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "mns.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "mns.labels" -}}
app.kubernetes.io/name: {{ include "mns.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: my-news
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" }}
{{- end -}}

{{- define "mns.selectorLabels" -}}
app.kubernetes.io/name: {{ include "mns.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: web-server
{{- end -}}

{{- define "mns.image" -}}
{{ .Values.image.repository }}:{{ .Values.image.tag }}
{{- end -}}

{{/* Secret name in use, or empty when no Secret is referenced */}}
{{- define "mns.secretName" -}}
{{- if .Values.secrets.existingSecret -}}
{{- .Values.secrets.existingSecret -}}
{{- else if .Values.secrets.create -}}
{{- printf "%s-secrets" (include "mns.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/* Optional secretKeyRef env entries for every supported key */}}
{{- define "mns.secretEnv" -}}
{{- $name := include "mns.secretName" . -}}
{{- if $name }}
{{- range $k := list "LLM_BACKEND" "GOOGLE_AI_KEY" "ANTHROPIC_API_KEY" "CLAUDE_MODEL" "GEMINI_MODEL" "NTFY_TOPIC" "NTFY_TOKEN" "DROPBOX_APP_KEY" "DROPBOX_APP_SECRET" "DROPBOX_REFRESH_TOKEN" }}
- name: {{ $k }}
  valueFrom:
    secretKeyRef:
      name: {{ $name }}
      key: {{ $k }}
      optional: true
{{- end }}
{{- end }}
{{- end -}}

{{- define "mns.mediaClaim" -}}
{{- default (printf "%s-data" (include "mns.fullname" .)) .Values.persistence.media.existingClaim -}}
{{- end -}}

{{- define "mns.credsClaim" -}}
{{- default (printf "%s-claude-creds" (include "mns.fullname" .)) .Values.persistence.claudeCreds.existingClaim -}}
{{- end -}}

{{- define "mns.deployConfigEnabled" -}}
{{- if .Values.settings }}true{{- end -}}
{{- end -}}

{{- define "mns.seedEnabled" -}}
{{- if .Values.seedConfig }}true{{- end -}}
{{- end -}}

{{/* Volume mounts shared by server and scraper (server omits nothing; same set) */}}
{{- define "mns.volumeMounts" -}}
{{- if .Values.persistence.media.enabled }}
- name: news-data
  mountPath: /app/data
{{- end }}
{{- if .Values.persistence.claudeCreds.enabled }}
- name: claude-creds
  mountPath: /root/.claude
{{- end }}
{{- if include "mns.seedEnabled" . }}
- name: seed-config
  mountPath: /app/seed-config.json
  subPath: seed-config.json
  readOnly: true
{{- end }}
{{- if include "mns.deployConfigEnabled" . }}
- name: deploy-config
  mountPath: /app/deploy-config.json
  subPath: deploy-config.json
  readOnly: true
{{- end }}
{{- end -}}

{{- define "mns.volumes" -}}
{{- if .Values.persistence.media.enabled }}
- name: news-data
  persistentVolumeClaim:
    claimName: {{ include "mns.mediaClaim" . }}
{{- end }}
{{- if .Values.persistence.claudeCreds.enabled }}
- name: claude-creds
  persistentVolumeClaim:
    claimName: {{ include "mns.credsClaim" . }}
{{- end }}
{{- if include "mns.seedEnabled" . }}
- name: seed-config
  configMap:
    name: {{ include "mns.fullname" . }}-seed-config
{{- end }}
{{- if include "mns.deployConfigEnabled" . }}
- name: deploy-config
  configMap:
    name: {{ include "mns.fullname" . }}-deploy-config
{{- end }}
{{- end -}}
