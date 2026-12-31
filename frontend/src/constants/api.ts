import type { SupportedLanguage } from '@/types/Language'

export const API_URL = import.meta.env.VITE_API_URL || 'http://127.0.0.1:8000'

export const DEFAULT_LANGUAGE: SupportedLanguage = 'python'

export type LanguageOption = {
  id: SupportedLanguage
  label: string
  extensions: readonly string[]
  accept: string
  attachLabel: string
  invalidFileCopy: (filename: string) => string
  placeholder: string
}

export const LANGUAGES: readonly LanguageOption[] = [
  {
    id: 'python',
    label: 'Python',
    extensions: ['.py'],
    accept: '.py',
    attachLabel: 'Attach a .py file',
    invalidFileCopy: filename => `Only .py files can be attached, and ${filename} isn't one.`,
    placeholder: 'Paste a Python function or class',
  },
  {
    id: 'typescript',
    label: 'TypeScript',
    extensions: ['.ts', '.tsx'],
    accept: '.ts,.tsx',
    attachLabel: 'Attach a .ts / .tsx file',
    invalidFileCopy: filename => `Only .ts or .tsx files can be attached, and ${filename} isn't one.`,
    placeholder: 'Paste a TypeScript function or class',
  },
]

export const languageOption = (id: SupportedLanguage): LanguageOption =>
  LANGUAGES.find(option => option.id === id) ?? LANGUAGES[0]
