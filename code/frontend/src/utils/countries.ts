/**
 * Country options for the profile form.
 *
 * The API stores an ISO 3166-1 alpha-2 code (validated server-side), so the form
 * must offer exactly those codes. Names are resolved through `Intl.DisplayNames`
 * rather than a hand-typed table: a translatable, always-correct list for no
 * data file, and the code is the only thing that has to stay stable.
 *
 * The phone dial code is a second table because the API stores a phone number as
 * one display string. The profile form splits that string into a code and a
 * national part so the two can be edited separately, then joins them again on
 * save.
 */

export interface CountryOption {
  /** ISO 3166-1 alpha-2, upper-case. */
  code: string
  name: string
  /** E.164 calling code, including the leading plus, e.g. `+380`. */
  dialCode: string
}

/**
 * The codes offered in the picker.
 *
 * A curated set rather than every ISO region: the list stays scannable, and a
 * missing country is a one-line addition. The API still accepts any valid
 * alpha-2 code, so nothing beyond this list is ever rejected on the server.
 */
const COUNTRY_CODES = [
  'AT', 'AU', 'BE', 'BG', 'BR', 'CA', 'CH', 'CN', 'CY', 'CZ',
  'DE', 'DK', 'EE', 'ES', 'FI', 'FR', 'GB', 'GR', 'HR', 'HU',
  'IE', 'IL', 'IN', 'IT', 'JP', 'KR', 'LT', 'LU', 'LV', 'MD',
  'MT', 'NL', 'NO', 'NZ', 'PL', 'PT', 'RO', 'RS', 'SE', 'SI',
  'SK', 'TR', 'UA', 'US',
] as const

/**
 * Calling code for each offered country.
 *
 * Typed as a complete record, so adding a country above without a dial code is
 * a compile error rather than an empty option in the picker.
 */
const DIAL_CODES: Record<(typeof COUNTRY_CODES)[number], string> = {
  AT: '+43',
  AU: '+61',
  BE: '+32',
  BG: '+359',
  BR: '+55',
  CA: '+1',
  CH: '+41',
  CN: '+86',
  CY: '+357',
  CZ: '+420',
  DE: '+49',
  DK: '+45',
  EE: '+372',
  ES: '+34',
  FI: '+358',
  FR: '+33',
  GB: '+44',
  GR: '+30',
  HR: '+385',
  HU: '+36',
  IE: '+353',
  IL: '+972',
  IN: '+91',
  IT: '+39',
  JP: '+81',
  KR: '+82',
  LT: '+370',
  LU: '+352',
  LV: '+371',
  MD: '+373',
  MT: '+356',
  NL: '+31',
  NO: '+47',
  NZ: '+64',
  PL: '+48',
  PT: '+351',
  RO: '+40',
  RS: '+381',
  SE: '+46',
  SI: '+386',
  SK: '+421',
  TR: '+90',
  UA: '+380',
  US: '+1',
}

/** The fallback for a profile whose country is empty or not in the list. */
export const DEFAULT_PHONE_COUNTRY = 'UA'

/** One `Intl.DisplayNames` instance per locale, built lazily. */
const regionNameCache = new Map<string, Intl.DisplayNames | null>()

function regionNamesFor(locale: string): Intl.DisplayNames | null {
  if (typeof Intl.DisplayNames !== 'function') return null

  const key = locale.trim() || 'en'
  const cached = regionNameCache.get(key)
  if (cached !== undefined) return cached

  try {
    const names = new Intl.DisplayNames([key], { type: 'region' })
    regionNameCache.set(key, names)
    return names
  } catch {
    // An unknown locale should not take the country picker down with it.
    regionNameCache.set(key, null)
    return null
  }
}

/**
 * Flag emoji from a region code.
 *
 * Built from the two regional-indicator symbols: 'UA' -> U+1F1FA U+1F1E6.
 * Returns an empty string for anything that is not a two-letter code, so a
 * half-typed value cannot render mojibake into the form.
 */
export function flagEmoji(code: string): string {
  const upper = code.trim().toUpperCase()
  if (!/^[A-Z]{2}$/.test(upper)) return ''
  return String.fromCodePoint(
    ...upper.split('').map((letter) => 0x1f1e6 + letter.charCodeAt(0) - 65),
  )
}

/**
 * Country options with names translated by `Intl.DisplayNames`.
 *
 * The codes and dial codes are fixed; only the display names follow the active
 * locale, so switching the interface language also switches "Poland" to
 * "Польща" without a hand-maintained translation table.
 */
export function countryOptions(locale: string = 'en'): CountryOption[] {
  const names = regionNamesFor(locale)
  return COUNTRY_CODES.map((code) => ({
    code,
    name: names?.of(code) ?? code,
    dialCode: DIAL_CODES[code],
  })).sort((a, b) => a.name.localeCompare(b.name, locale))
}

/** English country names, for callers that are not locale-aware. */
export const COUNTRIES: readonly CountryOption[] = countryOptions()

/** Longest prefix first, so `+380` is tried before a shorter overlapping code. */
const DIAL_CODES_BY_LENGTH = [...COUNTRIES].sort(
  (a, b) => b.dialCode.length - a.dialCode.length,
)

/** The dial code for an offered country, or an empty string. */
export function dialCodeFor(code: string | null | undefined): string {
  const upper = code?.trim().toUpperCase()
  if (!upper) return ''
  return COUNTRIES.find((country) => country.code === upper)?.dialCode ?? ''
}

/**
 * Split a stored phone number into the selected dial-code country and the
 * national part.
 *
 * The API keeps one display string, so the split lives in the form. A number
 * without a leading `+` is treated as national; an unknown `+...` prefix is kept
 * intact rather than silently rewritten with a different country's code.
 */
export function splitPhoneNumber(
  phone: string | null | undefined,
  fallbackCountry?: string | null,
): { countryCode: string; nationalNumber: string } {
  const value = phone?.trim() ?? ''
  const requestedFallback = fallbackCountry?.trim().toUpperCase() ?? ''
  const fallback = COUNTRIES.some((country) => country.code === requestedFallback)
    ? requestedFallback
    : DEFAULT_PHONE_COUNTRY

  if (value === '') return { countryCode: fallback, nationalNumber: '' }
  if (!value.startsWith('+')) return { countryCode: fallback, nationalNumber: value }

  // Prefer the profile's own country when its code matches, so a US profile
  // with a +1 number keeps US rather than picking the first +1 entry.
  const fallbackDial = dialCodeFor(fallback)
  if (fallbackDial !== '' && value.startsWith(fallbackDial)) {
    return {
      countryCode: fallback,
      nationalNumber: value.slice(fallbackDial.length).trim(),
    }
  }

  const match = DIAL_CODES_BY_LENGTH.find((country) => value.startsWith(country.dialCode))
  if (match === undefined) return { countryCode: fallback, nationalNumber: value }

  return {
    countryCode: match.code,
    nationalNumber: value.slice(match.dialCode.length).trim(),
  }
}

/** Human-readable name for a stored code; falls back to the code itself. */
export function countryLabel(
  code: string | null | undefined,
  locale: string = 'en',
): string {
  if (!code) return '—'
  return countryOptions(locale).find((country) => country.code === code.toUpperCase())?.name
    ?? code.toUpperCase()
}
