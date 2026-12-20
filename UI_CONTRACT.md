# PokeTokenBar UI behavior contract

This document records user-visible behavior that must survive visual redesigns and UI framework migrations. The tag `bruno/ultima-fea-pero-estable-2026-09-01` is the reference implementation when a detail is unclear.

## Compatibility rules

- A UI rewrite must preserve every value already supplied by the application model. Moving a screen to another toolkit is not permission to drop working behavior.
- The main window must remain usable at 520 by 640 pixels. Home must not use page-level scrolling; only lists that can genuinely overflow may scroll.
- Navigation stays horizontal at the top so every destination keeps an intuitive icon and a visible text label at the minimum width. Page bodies do not repeat the active tab name as a large heading.
- English is the default interface language. English, Spanish, and Galician are supported. The selected interface language also controls Pokémon names; when the API has no name in that language, the official English name is used.

## Home

- The application header is PokeTokenBar; Home does not repeat it as a page heading.
- Companion progress shows absolute token progress (`current / target`) and a separate level label. The level prefix is `Lv.` in English and `Nv.` in Spanish and Galician.
- Once loaded, the Home sprite stays visible and animating during automatic, button and F5 refreshes, even without usage provider rows. A reveal follows an actual companion species, egg or Shiny appearance change; unchanged results, progression and language changes do not replay it.
- Provider usage appears above official limits. Its height follows the visible provider count up to a maximum; it must not scroll while all rows fit, and it must stop at the final row when scrolling is necessary. Official limits receive the remaining space.
- Every timed official limit can show a depletion forecast. A missing forecast must have an explanation when the calculation lacks enough data.
- Codex reset credits show the available count and the earliest expiry. A UI change must not hide this data.
- Luna Reserve appears only when the Codex limits response reports that window.
- Compact tray and pet surfaces show the most relevant official limit even when local usage for that provider is zero today.
- Warning thresholds are based on used percentage, while notification text follows the selected Used or Remaining display mode.

## Collection and settings

- Pokédex cards use most of their image area. Selecting a card opens that companion as a large animated sprite; Previous and Next browse the full filtered collection across page boundaries, Left/Right do the same while Collection is focused, and Back restores the matching grid page. The grid pages fit the visible area without page scrolling.
- Catch history shows one large sprite per evolution stage, arrows between stages, progress copy and clear ownership labels. Active attempts have a Raising badge, released attempts have a neutral Released badge, and graduated attempts have no redundant Completed badge. Repeated attempts remain separate records; the Pokédex preserves the union of reached forms. The header does not duplicate the current stage sprite.
- The desktop representative setting belongs to the Desktop pet group and explains that it controls the tray icon and floating desktop pet.
- Representative choices include the Pokédex number and name. The Pokédex marks the current desktop representative and lets a collected variant become the representative from its animated detail view. Following the active companion remains an explicit option there and in Settings.
- Capture summaries describe completion or stage without repeating the Pokémon name already shown in the card.
- Bag icons and text share the same left edge at narrow widths. All egg tiers use one egg silhouette with escalating colors and rarity cues rather than unrelated circle symbols.
- A Windows login launch stays in the tray; the floating pet follows its saved preference and the main window opens only on a manual action. An existing login command is upgraded only when it points to the same executable.
- Settings → About shows the available version and, for compatible verified Release assets, a Download and install action with a localized in-app confirmation and download progress. Keep the manual Release link available. The current-version footer button always takes the user directly to About. When an update is available, a small amber upward arrow immediately follows the version and the entire button's tooltip shows the available version. The independent updater displays its own progress window during installation and startup verification.
- Available reset credits show no warning icon while neutral. A vector warning triangle appears only when expiry is warning (amber) or critical (red), using the same urgency rules as the row color in both themes.
- The single language setting controls the interface, Pokémon names, tray tooltip and context menu, desktop pet tooltip and context menu, and limit notifications.
- In-app tooltips use the current theme and disappear when the window loses focus. Refresh shows its F5 hint in the button tooltip. Settings provide a short tooltip and accessible description for every non-obvious control. Reset format calls the countdown option Time remaining rather than Time.
- Dark mode controls and secondary text retain readable contrast; combo boxes and numeric selectors use the same panel palette as the rest of the interface.
- The main window uses one integrated, theme-aware header with the app identity, status, native-equivalent minimize/maximize/close actions, drag, double-click maximize, edge resizing with an 8 px invisible hit area and 12 px corners mapped to the correct Qt edges, and Windows snapping when dragged to a screen edge. The maximize icon must repaint as a restore icon while maximized, and title-bar dragging must delegate to Windows even from the maximized state so restoring and moving remain available. It must not expose a separate light system title bar in dark mode.
- Page descriptions live in the navigation tooltips and accessible descriptions instead of consuming a row inside every page.
- Home keeps Refresh inside the companion card beside the prominent Pokémon name, without a redundant Current companion heading. Evolution details use a quieter, readable secondary tone, and the three companion text lines use relaxed spacing instead of collecting at the top. The animated companion sits in a large square frame with equal inner margins, and all progress content stays inside the card.
- Collection presents Pokédex and Captures as primary tabs without an enclosing panel. Compact rarity filters and an independent icon-only Shiny toggle share one row at minimum width. The page position sits centered between Previous and Next below the grid.
- Bag and Shop share the same slim wallet strip in the same position so the balance feels persistent while switching between them.
- Body copy must remain readable at the minimum window size. Ordinary labels are at least 12 px where the layout permits it; captions and metadata are at least 10 px.

## Regression coverage

Tests must cover the minimum window size, top navigation, all-language level prefixes, absolute companion progress, forecasts for both short and weekly timed limits, reset-credit summaries, numbered representative choices, evolution arrows, provider overflow geometry, animated companion rendering, zero-local-usage limit visibility, selected notification display mode, translated native menus, Pokédex detail navigation, capture status copy, settings grouping, tooltip help, and dark-mode control contrast.

