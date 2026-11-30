import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../api/client'
import type { JobInfo } from '../types/models'

export function useJobStream(projectId: string | null, onJobFinished?: (job: JobInfo) => void) {
  const [jobs, setJobs] = useState<JobInfo[]>([])
  const jobsRef = useRef<JobInfo[]>([])
  jobsRef.current = jobs
  const [activeJobId, setActiveJobId] = useState<string | null>(null)
  const sourceRef = useRef<EventSource | null>(null)
  const onFinishedRef = useRef(onJobFinished)
  onFinishedRef.current = onJobFinished

  const refreshJobs = useCallback(async () => {
    if (!projectId) return
    try {
      const res = await api.listJobs(projectId)
      setJobs(res.jobs)
    } catch {
      // ignore transient poll failures
    }
  }, [projectId])

  useEffect(() => {
    if (sourceRef.current) {
      sourceRef.current.close()
      sourceRef.current = null
    }
    setJobs([])
    setActiveJobId(null)
    void refreshJobs()
  }, [projectId, refreshJobs])

  const watchJob = useCallback((job: JobInfo) => {
    setJobs((prev) => [job, ...prev.filter((j) => j.job_id !== job.job_id)])
    setActiveJobId(job.job_id)

    if (sourceRef.current) {
      sourceRef.current.close()
      sourceRef.current = null
    }
    const es = new EventSource(`/api/jobs/${encodeURIComponent(job.job_id)}/stream`)
    sourceRef.current = es

    es.onmessage = (evt) => {
      try {
        const msg = JSON.parse(evt.data)
        if (msg.type === 'snapshot' && msg.job) {
          setJobs((prev) => [msg.job, ...prev.filter((j) => j.job_id !== msg.job.job_id)])
          if (msg.job.status === 'succeeded' || msg.job.status === 'failed') {
            es.close()
            onFinishedRef.current?.(msg.job)
          }
        } else if (msg.type === 'log') {
          setJobs((prev) =>
            prev.map((j) =>
              j.job_id === job.job_id
                ? { ...j, logs: [...j.logs.slice(-200), msg.line], log_count: j.log_count + 1 }
                : j,
            ),
          )
        } else if (msg.type === 'progress') {
          setJobs((prev) =>
            prev.map((j) =>
              j.job_id === job.job_id
                ? { ...j, stage: msg.stage, progress: msg.progress, status: 'running' }
                : j,
            ),
          )
        } else if (msg.type === 'done') {
          const existing = jobsRef.current.find((j) => j.job_id === job.job_id)
          const finishedJob: JobInfo | null = existing
            ? {
                ...existing,
                status: msg.status,
                progress: msg.status === 'succeeded' ? 1 : existing.progress,
                result: msg.result ?? existing.result,
                error: msg.error ?? null,
              }
            : null
          setJobs((prev) =>
            prev.map((j) =>
              j.job_id === job.job_id
                ? {
                    ...j,
                    status: msg.status,
                    progress: msg.status === 'succeeded' ? 1 : j.progress,
                    result: msg.result ?? j.result,
                    error: msg.error ?? null,
                  }
                : j,
            ),
          )
          es.close()
          if (sourceRef.current === es) {
            sourceRef.current = null
          }
          if (finishedJob) {
            onFinishedRef.current?.(finishedJob)
          } else {
            api
              .listJobs(job.project_id)
              .then((res) => {
                setJobs(res.jobs)
                const found = res.jobs.find((x) => x.job_id === job.job_id)
                if (found) onFinishedRef.current?.(found)
              })
              .catch(() => {})
          }
        }
      } catch {
        // ignore malformed chunk
      }
    }

    es.onerror = () => {
      es.close()
    }
  }, [])

  useEffect(() => {
    return () => {
      if (sourceRef.current) {
        sourceRef.current.close()
      }
    }
  }, [])

  const activeJob = jobs.find((j) => j.job_id === activeJobId) ?? jobs[0] ?? null

  return { jobs, activeJob, activeJobId, setActiveJobId, watchJob, refreshJobs }
}
