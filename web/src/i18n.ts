import i18n from 'i18next';
import { initReactI18next } from 'react-i18next';
import en from './locales/en.json';

/**
 * English is bundled (it is also the fallback for a missing key); every other language is its own chunk, loaded
 * before the first render when it is the user's language and on demand when the user switches.
 */
export const LANGUAGES = [
  { code: 'en', name: 'English' },
  { code: 'de', name: 'Deutsch' },
  { code: 'fr', name: 'Français' },
  { code: 'pl', name: 'Polski' },
  { code: 'ru', name: 'Русский' },
  { code: 'uk', name: 'Українська' },
] as const;
export type Lang = (typeof LANGUAGES)[number]['code'];

type Bundle = { default: Record<string, unknown> };
const LOADERS = import.meta.glob<Bundle>(['./locales/*.json', '!./locales/en.json']);

const KEY = 'mlp.lang';

function isLang(v: unknown): v is Lang {
  return LANGUAGES.some((l) => l.code === v) && (v === 'en' || `./locales/${v}.json` in LOADERS);
}

function initialLang(): Lang {
  try {
    const saved = localStorage.getItem(KEY);
    if (isLang(saved)) return saved;
  } catch {
    /* ignore */
  }
  for (const l of navigator.languages ?? [navigator.language]) {
    const base = l.toLowerCase().split('-')[0];
    if (isLang(base)) return base;
  }
  return 'en';
}

/** Loads the translations of a language once; an error leaves the English text (fallback) in place. */
async function load(lang: Lang): Promise<void> {
  if (lang === 'en' || i18n.hasResourceBundle(lang, 'translation')) return;
  const loader = LOADERS[`./locales/${lang}.json`];
  if (!loader) return;
  try {
    const mod = await loader();
    i18n.addResourceBundle(lang, 'translation', mod.default, true, true);
  } catch {
    /* offline or a stale chunk after an upgrade: English stays */
  }
}

let switching: Lang | null = null;

export function setLang(lang: Lang) {
  try {
    localStorage.setItem(KEY, lang);
  } catch {
    /* ignore */
  }
  switching = lang;
  void load(lang).then(() => {
    if (switching === lang) void i18n.changeLanguage(lang); // a later choice wins over a slower download
  });
}

const first = initialLang();

void i18n.use(initReactI18next).init({
  resources: { en: { translation: en } },
  partialBundledLanguages: true,
  lng: 'en',
  fallbackLng: 'en',
  supportedLngs: LANGUAGES.map((l) => l.code),
  // React escapes text itself; translations never go into HTML sinks.
  interpolation: { escapeValue: false },
  returnNull: false,
});

/** Resolves once the user's language is ready; the app renders after it, so there is no flash of English. */
export const i18nReady: Promise<unknown> = load(first).then(() => i18n.changeLanguage(first));

const sync = (lng: string) => document.documentElement.setAttribute('lang', lng);
sync(first);
i18n.on('languageChanged', sync);

export default i18n;
