import { useEffect, useState } from 'react'

export type StudioThemeId =
  | 'ikb'
  | 'safety-orange'
  | 'indigo-porcelain'
  | 'midnight-ink'

export interface StudioThemeMeta {
  id: StudioThemeId
  name: string
  family: 'swiss' | 'magazine'
  swatchBg: string
  swatchAccent: string
}

export const STUDIO_THEMES: StudioThemeMeta[] = [
  {
    id: 'ikb',
    name: '瑞士蓝',
    family: 'swiss',
    swatchBg: '#fafaf8',
    swatchAccent: '#002fa7',
  },
  {
    id: 'safety-orange',
    name: '安全橙',
    family: 'swiss',
    swatchBg: '#fafaf8',
    swatchAccent: '#e85520',
  },
  {
    id: 'indigo-porcelain',
    name: '青瓷纸',
    family: 'magazine',
    swatchBg: '#f1f3f5',
    swatchAccent: '#315d93',
  },
  {
    id: 'midnight-ink',
    name: '午夜墨',
    family: 'magazine',
    swatchBg: '#121110',
    swatchAccent: '#d4a04a',
  },
]

const STORAGE_KEY = 'videodub_studio_theme_v1'

function readInitialTheme(): StudioThemeId {
  try {
    const saved = window.localStorage.getItem(STORAGE_KEY) as StudioThemeId | null
    if (saved && STUDIO_THEMES.some((t) => t.id === saved)) {
      return saved
    }
  } catch {
    // ignore storage errors
  }
  return 'ikb'
}

function applyThemeToDocument(themeId: StudioThemeId) {
  const meta = STUDIO_THEMES.find((t) => t.id === themeId) ?? STUDIO_THEMES[0]
  document.documentElement.setAttribute('data-theme', meta.id)
  document.documentElement.setAttribute('data-family', meta.family)
}

export function useTheme() {
  const [theme, setThemeState] = useState<StudioThemeId>(readInitialTheme)

  useEffect(() => {
    applyThemeToDocument(theme)
    try {
      window.localStorage.setItem(STORAGE_KEY, theme)
    } catch {
      // ignore
    }
  }, [theme])

  return {
    theme,
    setTheme: setThemeState,
    themes: STUDIO_THEMES,
  }
}
