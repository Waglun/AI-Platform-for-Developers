(() => {
  'use strict';
  for (const form of document.querySelectorAll('[data-dispute-form]')) {
    const choices = [...form.querySelectorAll('input[name="approve"], input[name="reject"]')];
    const validate = () => {
      choices[0].setCustomValidity(
        choices.filter(choice => choice.checked).length === 1 ? '' : 'Выберите один вариант решения.');
      form.querySelector('input[name="client_name"]').required = choices[0].checked;
    };
    for (const choice of choices) choice.addEventListener('change', () => {
      if (choice.checked) for (const other of choices) if (other !== choice) other.checked = false;
      validate();
    });
    validate();
    window.addEventListener('pageshow', validate);
  }
})();
