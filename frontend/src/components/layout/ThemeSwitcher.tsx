import { STUDIO_THEMES, type StudioThemeId } from '../../stores/useTheme'

interface Props {
  theme: StudioThemeId
  onChange: (theme: StudioThemeId) => void
}

export function ThemeSwitcher({ theme, onChange }: Props) {
  return (
    <div
      className="inline-flex items-center gap-1 border border-[var(--line)] bg-[var(--paper-2)] px-1.5 py-1"
      style={{ borderRadius: 'var(--radius-ctl)' }}
      title="切换界面配色风格"
    >
      {STUDIO_THEMES.map((t) => {
        const active = theme === t.id
        return (
          <button
            key={t.id}
            type="button"
            onClick={() => onChange(t.id)}
            title={t.name}
            className={`inline-flex items-center gap-1.5 px-2 py-0.5 text-xs font-medium transition ${
              active
                ? 'bg-[var(--surface)] text-[var(--text-primary)] ring-1 ring-[var(--ink)]'
                : 'text-[var(--text-secondary)] hover:text-[var(--text-primary)]'
            }`}
            style={{ borderRadius: 'var(--radius-ctl)' }}
          >
            <span
              className="inline-flex h-3 w-3 shrink-0 items-center justify-center rounded-full border border-black/25"
              style={{ backgroundColor: t.swatchBg }}
            >
              <span
                className="h-1.5 w-1.5 rounded-full"
                style={{ backgroundColor: t.swatchAccent }}
              />
            </span>
            <span className="hidden 2xl:inline">{t.name}</span>
          </button>
        )
      })}
    </div>
  )
}
