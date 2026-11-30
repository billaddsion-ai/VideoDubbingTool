import { useState } from 'react'
import { ProjectsPage } from './pages/ProjectsPage'
import { WorkspacePage } from './pages/WorkspacePage'
import { useTheme } from './stores/useTheme'
import type { StageId } from './types/models'

export function App() {
  const { theme, setTheme } = useTheme()
  const [selectedProject, setSelectedProject] = useState<string | null>(null)
  const [initialStage, setInitialStage] = useState<StageId | undefined>(undefined)

  if (!selectedProject) {
    return (
      <ProjectsPage
        theme={theme}
        onChangeTheme={setTheme}
        onOpenProject={(pid, stage) => {
          setInitialStage(stage)
          setSelectedProject(pid)
        }}
      />
    )
  }

  return (
    <WorkspacePage
      key={selectedProject}
      projectId={selectedProject}
      initialStage={initialStage}
      theme={theme}
      onChangeTheme={setTheme}
      onBackHome={() => {
        setSelectedProject(null)
        setInitialStage(undefined)
      }}
      onSwitchProject={(newId) => {
        setInitialStage(undefined)
        setSelectedProject(newId)
      }}
    />
  )
}

export default App
