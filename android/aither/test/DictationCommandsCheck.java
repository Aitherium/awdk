package com.aitherium.aither;

/** Desktop JDK 11 unit tests for DictationCommands (parity with awnix-dictate & win-input-bridge). */
public final class DictationCommandsCheck {
    private static int passed = 0;

    private static void eq(String name, Object got, Object want) {
        if (want == null ? got != null : !want.equals(got)) {
            throw new AssertionError(name + ": got=" + got + " want=" + want);
        }
        passed++;
    }

    public static void main(String[] args) {
        String fixed = DictationCommands.applyLexiconAndSpacing("using Ausil Nitrous on " + "Ae" + "therOS from scratch.I love it");
        eq("lexicon+spacing", fixed, "using awzeal-nitrous on AitherOS from scratch. I love it");
        eq("idempotent", DictationCommands.applyLexiconAndSpacing(fixed), fixed);
        eq("awcopilot+awnix", DictationCommands.applyLexiconAndSpacing("open aw copilot on on nix with komodo"),
                "open awcopilot on awnix with Kimodo");

        eq("hallucination-thanks", DictationCommands.isHallucination("Thank you."), true);
        eq("hallucination-real", DictationCommands.isHallucination("Ship AitherOS"), false);

        DictationCommands.Action a1 = DictationCommands.parse("Hey Aither, press enter.");
        eq("key-enter-kind", a1.kind, DictationCommands.Kind.KEY);
        eq("key-enter-val", a1.text, "enter");

        DictationCommands.Action a2 = DictationCommands.parse("Hey, select all that text and replace it with hello " + "Ae" + "therOS");
        eq("replace-all-kind", a2.kind, DictationCommands.Kind.REPLACE_ALL);
        eq("replace-all-text", a2.text, "hello AitherOS");

        DictationCommands.Action a3 = DictationCommands.parse("replace Ausil with Nitrous");
        eq("edit-replace-kind", a3.kind, DictationCommands.Kind.EDIT_REPLACE);
        eq("edit-replace-old", a3.text, "awzeal");
        eq("edit-replace-new", a3.secondary, "awzeal-nitrous");

        DictationCommands.Action a4 = DictationCommands.parse("delete last sentence.");
        eq("delete-last-kind", a4.kind, DictationCommands.Kind.DELETE_LAST_SENTENCE);

        DictationCommands.Action a5 = DictationCommands.parse("ship it now and press enter");
        eq("trailing-enter-kind", a5.kind, DictationCommands.Kind.TEXT);
        eq("trailing-enter-text", a5.text, "ship it now");
        eq("trailing-enter-flag", a5.pressEnter, true);

        eq("delete-last-sentence", DictationCommands.deleteLastSentence("First sentence. Second sentence."), "First sentence.");
        eq("exact-replace", DictationCommands.applyExactReplace("Running on Linux", "linux", "AitherOS"), "Running on AitherOS");
        eq("auto-space", DictationCommands.withAutoLeadingSpace("Hello world.", "Next line."), "Hello world. Next line.");
        eq("auto-space-punct", DictationCommands.withAutoLeadingSpace("Hello", "!"), "Hello!");

        System.out.println("DictationCommandsCheck: PASS (" + passed + " assertions)");
    }
}
