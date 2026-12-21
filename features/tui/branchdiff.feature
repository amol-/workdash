@feature:F-TUI-BRANCHDIFF-VIEW
Feature: Review and write changes in the branch diff viewer

  @id:F-BRANCHDIFF-S004
  Scenario: Review changes in a different file
    Given the diff viewer is open on the first of two changed files
    When I press k, press j, and then click the second file
    Then I see the second file's changes, the first file's changes, and the second file's changes again
    And the footer shows Scroll, then j/k Prev/Next file, then Copy, then i/e/d Insert/Edit/Delete line

  @id:F-BRANCHDIFF-S009
  Scenario: Read the end of a wide changed line
    Given the diff viewer is open on a changed line whose end is off screen
    When I press Right to read farther along the line and Left to return
    Then I see the end of the changed line before returning to its beginning

  @id:F-BRANCHDIFF-S010
  Scenario: Insert text above a working-tree line
    Given the diff viewer is open on a changed file with an indented line farther down
    When I press Space then Down to select the indented line and press i
    Then the editor opens blank with the cursor at the start of the first line
    When I type a first line, press Shift+Enter, indent a second line, and press Enter
    Then both lines are inserted above the target with its indentation and the second line's extra indentation is preserved
    And the first inserted line is selected at the target's previous screen row without a jump to the top

  @id:F-BRANCHDIFF-S011
  Scenario: Cancel writing above a working-tree line
    Given the diff viewer is open on a changed file
    When I press i, start writing, and press Escape
    Then the editor closes and the file remains unchanged

  @id:F-BRANCHDIFF-S030
  Scenario: Edit a selected working-tree line
    Given the diff viewer is open on a changed file with an indented line farther down
    When I press Space then Down to select the indented line and press e
    Then the editor opens with the selected line's text flush left
    When I append to the text, press Shift+Enter, type a second line, and press Enter
    Then the new text replaces the selected line and inherits its indentation
    And the first replacement line is selected at the target's previous screen row without a jump to the top

  @id:F-BRANCHDIFF-S031
  Scenario: Cancel changing a selected working-tree line
    Given the diff viewer is open on a changed file with an indented line farther down
    When I press Space then Down to select the indented line and press e
    And I change the text and press Escape
    Then the editor closes and the selected line remains unchanged

  @id:F-BRANCHDIFF-S032
  Scenario: Blank a selected working-tree line without removing it
    Given the diff viewer is open on a changed file with an indented line farther down
    When I press Space then Down to select the indented line and press e
    And I clear the text and press Enter
    Then the selected line is blank and the following line has not moved

  @id:F-BRANCHDIFF-S012
  Scenario: Delete a selected working-tree line
    Given the diff viewer is open on a changed file with an indented line farther down
    When I press Space then Down to select the indented line and press d
    Then that line is removed from the file and its successor is selected at the same screen row without a jump to the top

  @id:F-BRANCHDIFF-S033
  Scenario: Select a binary file
    Given the diff viewer lists a changed text file and a binary file
    When I select the binary file
    Then I see a message that the diff is not available for binary files

  @id:F-BRANCHDIFF-S029
  Scenario: Page down and edit without losing my place
    Given the diff viewer is open on a file with many changed lines
    When I press Space from the grouped Scroll hint
    Then the diff shows later changes with a working-tree line selected near the previous screen row
    When I press Down and then d
    Then the next working-tree line on that page is removed from the file
