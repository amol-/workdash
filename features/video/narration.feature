@feature:F-VIDEO-NARRATION
Feature: Prepare offline video narration

  @id:F-VIDEO-NARRATION-S001
  Scenario: Supply a phonetic pronunciation without changing the caption
    Given a reviewed video edit with narration "Echo"
    And a narration phrase with caption "Echo" and phonetic spoken input "ˈɛkoʊ"
    When the director prepares offline narration
    Then the speech uses the supplied phonetic pronunciation
    And the caption remains "Echo"
